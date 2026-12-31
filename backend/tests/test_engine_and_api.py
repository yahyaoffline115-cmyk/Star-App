from fastapi.testclient import TestClient

from app import accounts
from app.db import SessionLocal
from app import ledger


def test_scores_come_with_four_reasons(star):
    row = star.frauds[0]
    from app.scoring import engineer

    prob, reasons = star.scorer.score(engineer(row))
    assert 0.0 <= prob <= 1.0
    assert len(reasons) == 4
    assert all({"feature", "value", "impact"} <= set(r) for r in reasons)


def test_replay_and_simulate_feed_the_stats(star):
    for _ in range(25):
        star.replay_step()
    star.simulate(fraud=True)
    snap = star.stats.snapshot()
    assert snap["payments"] == 26
    assert snap["posted"] + snap["held"] + snap["declined"] == 26
    with SessionLocal() as s:
        assert ledger.check(s)["balanced"]


def test_stress_test_balances(star):
    summary = star.stress(count=200, workers=8)
    assert summary["posted"] + summary["held"] + summary["declined"] + summary["retries_caught"] == 200
    assert summary["books"]["balanced"]
    assert summary["p95_ms"] >= summary["p50_ms"] > 0


def test_api_payment_is_retry_safe(star):
    from app.main import app
    from app.scoring import engineer

    with TestClient(app) as client:
        feats = engineer(star.legit[0])
        body = {"from_account": "c_mei", "to_account": "m_coffee", "amount_cents": 450, "features": feats}
        first = client.post("/v1/payments", json=body, headers={"Idempotency-Key": "api-key-0001"})
        again = client.post("/v1/payments", json=body, headers={"Idempotency-Key": "api-key-0001"})
        assert first.status_code == 200 and again.status_code == 200
        assert first.headers["Idempotent-Replayed"] == "false"
        assert again.headers["Idempotent-Replayed"] == "true"
        assert first.json()["id"] == again.json()["id"]
        clash = client.post("/v1/payments", json={**body, "amount_cents": 999}, headers={"Idempotency-Key": "api-key-0001"})
        assert clash.status_code == 409
        overview = client.get("/v1/overview").json()
        assert overview["books"]["balanced"]
        assert {"accounts", "recent", "review_queue", "stats", "model", "settings"} <= set(overview)
        assert client.patch("/v1/settings", json={"threshold": 40}).json()["threshold"] == 40
        held = client.post("/v1/simulate", json={"fraud": True}).json()
        if held["status"] == "held":
            assert client.post(f"/v1/transfers/{held['id']}/reject").json()["status"] == "rejected"
        assert client.get("/v1/ledger/check").json()["balanced"]


def test_sandbox_starts_over_when_full(star):
    from sqlalchemy import func, select

    from app.db import Transfer

    for _ in range(6):
        star.replay_step()
    assert star.over_limit(6)
    assert not star.over_limit(7) and not star.over_limit(0)
    star.start_over()
    assert star.stats.payments == 0
    with SessionLocal() as s:
        payments = s.scalar(select(func.count()).select_from(Transfer).where(Transfer.kind == "card_payment"))
        assert payments == 0
        assert ledger.check(s)["balanced"]
    star.sandbox = False
    assert not star.over_limit(1)
