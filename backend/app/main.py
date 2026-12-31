"""Star's HTTP API."""

import asyncio
import json
import random
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import select

from . import ledger, rules, webhooks
from .db import Account, SessionLocal, Transfer, init_db
from .service import Engine
from .settings import settings


async def start_over(e: Engine, reason: str) -> None:
    await run_in_threadpool(e.start_over)
    e.broadcaster.publish({"type": "reset", "reason": reason, "limit": settings.max_payments})


async def replay_loop(app: FastAPI) -> None:
    """Live traffic: replay held-out real transactions, arriving at random like real payments.

    Traffic only flows while someone has the dashboard open, so an idle server writes nothing.
    """
    eng: Engine = app.state.engine
    while True:
        await asyncio.sleep(random.expovariate(settings.replay_per_second))
        if eng.paused or not eng.broadcaster.subscribers:
            continue
        try:
            if eng.over_limit(settings.max_payments):
                await start_over(eng, "limit")
            await run_in_threadpool(eng.replay_step)
        except Exception as exc:  # keep the stream alive through one bad step
            print("replay step failed:", exc)


async def chargeback_loop(app: FastAPI) -> None:
    """Frauds that got through come back as chargebacks once the cardholder notices."""
    eng: Engine = app.state.engine
    while True:
        await asyncio.sleep(3)
        try:
            await run_in_threadpool(eng.sweep_chargebacks)
        except Exception as exc:
            print("chargeback sweep failed:", exc)


async def relay_tick(eng: Engine, client: httpx.AsyncClient) -> int:
    """One pass of the webhook relay: fan out new events, send what's due, record the answers."""
    await run_in_threadpool(eng.relay.fan_out)
    due = await run_in_threadpool(eng.relay.claim_due)
    if not due:
        return 0
    results = await asyncio.gather(*(webhooks.send(client, out) for out in due))
    changed = await run_in_threadpool(eng.relay.record, list(results))
    await run_in_threadpool(eng.publish_webhooks, changed)
    return len(changed)


async def relay_loop(app: FastAPI) -> None:
    eng: Engine = app.state.engine
    # trust_env=False: deliveries go straight to the merchant, never through a proxy.
    async with httpx.AsyncClient(timeout=httpx.Timeout(5.0), trust_env=False) as client:
        while True:
            await asyncio.sleep(0.5)
            try:
                await relay_tick(eng, client)
            except Exception as exc:
                print("webhook relay failed:", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db(sandbox=settings.sandbox)
    eng = Engine(
        SessionLocal,
        settings.model_dir,
        sandbox=settings.sandbox,
        chargeback_after_seconds=settings.chargeback_after_seconds,
        chargeback_fee_cents=settings.chargeback_fee_cents,
        webhook_base_url=settings.webhook_base_url,
    )
    await run_in_threadpool(eng.start)
    eng.broadcaster.attach(asyncio.get_running_loop())
    app.state.engine = eng
    tasks = []
    if settings.replay_enabled:
        tasks += [asyncio.create_task(replay_loop(app)), asyncio.create_task(chargeback_loop(app))]
    if settings.webhooks_enabled:
        tasks.append(asyncio.create_task(relay_loop(app)))
    yield
    for task in tasks:
        task.cancel()


app = FastAPI(title="Star", version="1.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Idempotent-Replayed"],
)


@app.exception_handler(ledger.LedgerError)
async def ledger_error(_request: Request, exc: ledger.LedgerError):
    return JSONResponse(status_code=exc.status_code, content={"error": str(exc)})


def eng(request: Request) -> Engine:
    return request.app.state.engine


# ---- reads ---------------------------------------------------------------------------


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/v1/overview")
def overview(request: Request):
    """Everything the dashboard needs on first load."""
    e = eng(request)
    with SessionLocal() as session:
        accts = session.scalars(select(Account).order_by(Account.kind, Account.id)).all()
        recent = session.scalars(
            select(Transfer).where(Transfer.kind == "card_payment").order_by(Transfer.id.desc()).limit(120)
        ).all()
        held = session.scalars(select(Transfer).where(Transfer.status == "held").order_by(Transfer.id.desc()).limit(50)).all()
        books = ledger.check(session)
    return {
        "accounts": [{"id": a.id, "name": a.name, "kind": a.kind, "balance_cents": a.balance_cents} for a in accts],
        "recent": [e.summarize(t) for t in reversed(recent)],
        "review_queue": [e.summarize(t) for t in held],
        "stats": e.stats.snapshot(),
        "books": books,
        "settings": {
            "threshold": round(e.threshold * 100, 2),
            "paused": e.paused,
            "sandbox": e.sandbox,
            "chargeback_after_seconds": e.chargeback_after_seconds,
            "chargeback_fee_cents": e.chargeback_fee_cents,
        },
        "model": model_card(e),
        "rules": e.rules_view(),
        "rule_fields": rules_schema(),
        "disputes": e.recent_reversals(),
        "webhooks": e.webhooks_view(),
    }


def rules_schema() -> dict:
    return {
        "fields": [{"id": k, **v} for k, v in rules.FIELDS.items()],
        "number_ops": list(rules.NUMBER_OPS),
        "merchant_ops": list(rules.MERCHANT_OPS),
        "actions": list(rules.ACTIONS),
        "max_rules": rules.MAX_RULES,
        "max_clauses": rules.MAX_CLAUSES,
    }


def model_card(e: Engine) -> dict:
    meta = e.scorer.meta
    return {
        "name": meta.get("name"),
        "stand_in": meta.get("stand_in", False),
        "data": meta.get("data"),
        "metrics": meta.get("metrics"),
        "baseline": meta.get("baseline"),
        "importance": meta.get("importance", [])[:8],
        "trained_at": meta.get("trained_at"),
        "default_threshold": round(e.scorer.default_threshold * 100, 2),
        "replay": {"rows": len(e.replay_rows), "frauds": len(e.frauds)},
    }


@app.get("/v1/model")
def model(request: Request):
    return model_card(eng(request))


@app.get("/v1/accounts")
def list_accounts():
    with SessionLocal() as session:
        return [
            {"id": a.id, "name": a.name, "kind": a.kind, "balance_cents": a.balance_cents}
            for a in session.scalars(select(Account).order_by(Account.kind, Account.id)).all()
        ]


@app.get("/v1/transfers/{transfer_id}")
def get_transfer(transfer_id: int, request: Request):
    """One transfer. A card payment also lists its refunds and chargebacks, and what's left to refund."""
    return eng(request).payment_detail(transfer_id)


@app.get("/v1/rules")
def list_rules(request: Request):
    return {"rules": eng(request).rules_view(), **rules_schema()}


@app.get("/v1/webhooks")
def webhook_status(request: Request):
    return eng(request).webhooks_view()


@app.get("/v1/ledger/check")
def books():
    with SessionLocal() as session:
        return ledger.check(session)


@app.get("/v1/stream")
async def stream(request: Request):
    e = eng(request)
    queue = e.broadcaster.subscribe()

    async def events():
        try:
            yield f"data: {json.dumps({'type': 'hello', 'stats': e.stats.snapshot()})}\n\n"
            while True:
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=15)
                    yield f"data: {data}\n\n"
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        break
                    yield ": keep-alive\n\n"
        finally:
            e.broadcaster.unsubscribe(queue)

    return StreamingResponse(
        events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


# ---- writes --------------------------------------------------------------------------


class CardPayment(BaseModel):
    from_account: str
    to_account: str
    amount_cents: int = Field(gt=0, le=100_000_000)
    # The 30 model inputs: V1..V28 (bank signals), Amount and Hour.
    features: dict[str, float]


@app.post("/v1/payments")
async def create_payment(body: CardPayment, request: Request, idempotency_key: str = Header(min_length=8, max_length=80)):
    """Score a card payment and post it, hold it for review, or decline it. Retry-safe."""
    e = eng(request)
    missing = [f for f in e.scorer.features if f not in body.features]
    if missing:
        raise HTTPException(422, f"Missing features: {', '.join(missing[:5])}")
    req = ledger.TransferRequest(
        idempotency_key=idempotency_key,
        from_account_id=body.from_account,
        to_account_id=body.to_account,
        amount_cents=body.amount_cents,
        features=body.features,
    )
    result = await run_in_threadpool(e.pay, req)
    return JSONResponse(e.summarize(result.transfer), headers={"Idempotent-Replayed": str(result.replayed).lower()})


class Simulate(BaseModel):
    fraud: bool = False


@app.post("/v1/simulate")
async def simulate(body: Simulate, request: Request):
    """Send one real held-out transaction through Star: a known fraud or a normal one."""
    e = eng(request)
    result = await run_in_threadpool(e.simulate, body.fraud)
    return e.summarize(result.transfer)


@app.post("/v1/simulate/retry")
async def retry_last(request: Request):
    """Resend the most recent card payment with the same key, the way a flaky client would."""
    e = eng(request)
    with SessionLocal() as session:
        t = session.scalar(select(Transfer).where(Transfer.kind == "card_payment").order_by(Transfer.id.desc()).limit(1))
    if t is None:
        raise HTTPException(404, "No payment to retry yet")
    req = ledger.TransferRequest(
        idempotency_key=t.idempotency_key,
        from_account_id=t.from_account_id,
        to_account_id=t.to_account_id,
        amount_cents=t.amount_cents,
        features=t.features,
    )
    result = await run_in_threadpool(e.pay, req)
    return {"replayed": result.replayed, "transfer": e.summarize(result.transfer)}


@app.post("/v1/transfers/{transfer_id}/approve")
async def approve(transfer_id: int, request: Request):
    e = eng(request)
    return e.summarize(await run_in_threadpool(e.review, transfer_id, True))


@app.post("/v1/transfers/{transfer_id}/reject")
async def reject(transfer_id: int, request: Request):
    e = eng(request)
    return e.summarize(await run_in_threadpool(e.review, transfer_id, False))


class RefundBody(BaseModel):
    # Leave out to refund everything that hasn't gone back yet.
    amount_cents: int | None = Field(None, gt=0, le=100_000_000)


@app.post("/v1/payments/{payment_id}/refund")
async def refund(
    payment_id: int, body: RefundBody, request: Request, idempotency_key: str = Header(min_length=8, max_length=80)
):
    """Give back all or part of a posted payment, as a new transfer. Retry-safe."""
    e = eng(request)
    r = await run_in_threadpool(e.refund, payment_id, body.amount_cents, idempotency_key)
    return JSONResponse(
        {"refund": e.summarize(r.transfer), "refundable_cents": r.refundable_cents},
        headers={"Idempotent-Replayed": str(r.replayed).lower()},
    )


class Clause(BaseModel):
    field: str
    op: str
    value: float | str


class RuleBody(BaseModel):
    name: str | None = Field(None, max_length=80)
    action: str
    clauses: list[Clause] = Field(min_length=1, max_length=rules.MAX_CLAUSES)


@app.post("/v1/rules")
async def add_rule(body: RuleBody, request: Request):
    e = eng(request)
    return await run_in_threadpool(e.add_rule, body.name, body.action, [c.model_dump() for c in body.clauses])


class RuleToggle(BaseModel):
    enabled: bool


@app.patch("/v1/rules/{rule_id}")
async def toggle_rule(rule_id: int, body: RuleToggle, request: Request):
    e = eng(request)
    await run_in_threadpool(e.set_rule_enabled, rule_id, body.enabled)
    return {"rules": e.rules_view()}


@app.delete("/v1/rules/{rule_id}")
async def delete_rule(rule_id: int, request: Request):
    e = eng(request)
    await run_in_threadpool(e.delete_rule, rule_id)
    return {"rules": e.rules_view()}


class WebhookMode(BaseModel):
    mode: str


@app.patch("/v1/webhooks")
async def set_merchant_mode(body: WebhookMode, request: Request):
    """Sandbox only: make the demo merchant servers healthy, flaky or down."""
    e = eng(request)
    if not e.sandbox:
        raise HTTPException(403, "Locked outside the sandbox")
    if body.mode not in webhooks.DemoMerchants.MODES:
        raise HTTPException(422, f"Mode must be one of: {', '.join(webhooks.DemoMerchants.MODES)}")
    e.merchant_servers.mode = body.mode
    view = await run_in_threadpool(e.webhooks_view)
    e.broadcaster.publish({"type": "webhooks", "deliveries": [], **{k: view[k] for k in ("counts", "mode", "received")}})
    return view


@app.post("/demo/merchants/{merchant_id}/webhooks")
async def demo_merchant_receiver(merchant_id: str, request: Request):
    """A merchant's webhook endpoint, hosted here for the demo. Checks the signature, ignores repeats."""
    body = await request.body()
    status, payload = eng(request).merchant_servers.handle(merchant_id, body, request.headers.get(webhooks.SIGNATURE_HEADER))
    return JSONResponse(payload, status_code=status)


class StressBody(BaseModel):
    count: int = Field(1000, ge=10, le=2000)


@app.post("/v1/stress")
async def stress(body: StressBody, request: Request):
    e = eng(request)
    return await run_in_threadpool(e.stress, body.count)


class SettingsBody(BaseModel):
    threshold: float | None = Field(None, ge=1, le=99)
    paused: bool | None = None


@app.patch("/v1/settings")
def update_settings(body: SettingsBody, request: Request):
    e = eng(request)
    if not e.sandbox:
        raise HTTPException(403, "Settings are locked outside the sandbox")
    if body.threshold is not None:
        e.threshold = body.threshold / 100
    if body.paused is not None:
        e.paused = body.paused
    payload = {"threshold": round(e.threshold * 100, 2), "paused": e.paused, "sandbox": e.sandbox}
    e.broadcaster.publish({"type": "settings", "settings": payload})
    return payload


@app.post("/v1/reset")
async def reset(request: Request):
    """Sandbox only: wipe the ledger and start over with fresh accounts."""
    await start_over(eng(request), "manual")
    return {"ok": True}


# ---- dashboard -----------------------------------------------------------------------

# One server for everything: when the dashboard has been built, serve it next to the API.
# Mounted last, so every API route above wins.
if settings.web_dir.is_dir():
    app.mount("/", StaticFiles(directory=settings.web_dir, html=True), name="dashboard")
