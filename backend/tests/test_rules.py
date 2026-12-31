import pytest
from fastapi.testclient import TestClient

from app import ledger, rules
from app.db import SessionLocal
from app.scoring import engineer

MERCHANTS = {"m_grocery", "m_coffee", "m_electronics"}


def payment(star, row, key, to="m_grocery", cents=2500):
    return ledger.TransferRequest(
        idempotency_key=key,
        from_account_id="c_amina",
        to_account_id=to,
        amount_cents=cents,
        features=engineer(row),
        label_fraud=bool(row["Class"]),
    )


def compiled(rule_id, action, clauses):
    return rules.CompiledRule(rule_id, f"rule {rule_id}", action, tuple(clauses))


def test_validate_cleans_good_rules_and_refuses_bad_ones():
    ok = rules.validate("review", [{"field": "amount", "op": ">", "value": "2000"}], MERCHANTS)
    assert ok == [{"field": "amount", "op": ">", "value": 2000.0}]
    bad = [
        ("hold", [{"field": "amount", "op": ">", "value": 1}]),  # unknown action
        ("review", []),  # no conditions
        ("review", [{"field": "country", "op": "is", "value": "US"}]),  # unknown field
        ("review", [{"field": "amount", "op": "is", "value": 5}]),  # wrong operator for a number
        ("review", [{"field": "risk", "op": ">", "value": 150}]),  # out of range
        ("review", [{"field": "amount", "op": ">", "value": "lots"}]),  # not a number
        ("block", [{"field": "merchant", "op": "is", "value": "m_nowhere"}]),  # unknown merchant
        ("block", [{"field": "amount", "op": ">", "value": 1}] * 4),  # too many conditions
    ]
    for action, clauses in bad:
        with pytest.raises(rules.RuleError):
            rules.validate(action, clauses, MERCHANTS)


def test_block_beats_allow_beats_review():
    facts = {"amount": 3000.0, "risk": 95.0, "hour": 3.0, "merchant": "m_electronics"}
    review = compiled(1, "review", [{"field": "amount", "op": ">", "value": 2000.0}])
    allow = compiled(2, "allow", [{"field": "merchant", "op": "is", "value": "m_electronics"}])
    block = compiled(3, "block", [{"field": "risk", "op": ">=", "value": 90.0}, {"field": "hour", "op": "<", "value": 5.0}])
    assert rules.evaluate([review, allow, block], facts) is block
    assert rules.evaluate([review, allow], facts) is allow
    assert rules.evaluate([review], facts) is review
    # Every clause has to match.
    assert rules.evaluate([block], {**facts, "hour": 14.0}) is None


def test_default_rules_are_seeded(star):
    view = star.rules_view()
    assert [r["action"] for r in view] == ["review", "block", "allow"]
    assert [r["enabled"] for r in view] == [True, True, False]
    assert view[0]["description"] == "amount > $2,000"
    assert view[2]["description"] == "merchant is Morning Coffee and amount < $15"


def test_review_rule_holds_a_large_safe_payment(star):
    res = star.pay(payment(star, star.legit[0], "big-legit", cents=2_500_00))
    t = res.transfer
    assert t.status == "held" and t.reason == "rule_review"
    assert t.rule_name == "Review purchases over $2,000"
    assert star.summarize(t)["rule"]["name"] == "Review purchases over $2,000"


def test_block_rule_declines_without_moving_money(star):
    before = star.stats.snapshot()
    surest = max(star.frauds, key=lambda r: star.scorer.score(engineer(r))[0])
    res = star.pay(payment(star, surest, "big-fraud", cents=900_00))
    t = res.transfer
    assert t.risk_score >= 0.9
    assert t.status == "declined" and t.reason == "blocked_by_rule"
    with SessionLocal() as s:
        assert ledger.check(s)["balanced"]
        assert ledger.reversed_cents(s, t.id) == 0
    after = star.stats.snapshot()
    assert after["caught"] == before["caught"] + 1
    assert after["blocked_fraud_cents"] == before["blocked_fraud_cents"] + 900_00


def test_allow_rule_lets_a_risky_payment_through(star):
    coffee = next(r for r in star.rules_view() if r["action"] == "allow")
    star.set_rule_enabled(coffee["id"], True)
    risky = next(r for r in star.frauds if star.scorer.score(engineer(r))[0] >= star.threshold)
    res = star.pay(payment(star, risky, "small-coffee", to="m_coffee", cents=8_50))
    assert res.transfer.risk_score >= star.threshold, "the model alone would have held it"
    assert res.transfer.status == "posted" and res.transfer.reason == "allowed_by_rule"


def test_hits_are_counted_and_recounted_after_a_restart(star):
    for i in range(3):
        star.pay(payment(star, star.legit[i], f"hit-{i}", cents=2_100_00))
    review = star.rules_view()[0]
    assert review["hits"] == 3
    star.rule_hits = {}
    star.rebuild_stats()
    assert star.rules_view()[0]["hits"] == 3


def test_rules_api_adds_toggles_and_deletes(star):
    from app.main import app

    with TestClient(app) as client:
        created = client.post(
            "/v1/rules",
            json={"action": "block", "clauses": [{"field": "hour", "op": "<", "value": 4}, {"field": "amount", "op": ">=", "value": 1000}]},
        )
        assert created.status_code == 200, created.text
        rule = created.json()
        assert rule["name"] == "Block when hour of day < 4 and amount >= $1,000"
        assert client.patch(f"/v1/rules/{rule['id']}", json={"enabled": False}).json()["rules"][-1]["enabled"] is False
        bad = client.post("/v1/rules", json={"action": "review", "clauses": [{"field": "risk", "op": ">", "value": 500}]})
        assert bad.status_code == 400 and "between" in bad.json()["error"]
        remaining = client.delete(f"/v1/rules/{rule['id']}").json()["rules"]
        assert rule["id"] not in [r["id"] for r in remaining]
        assert client.delete(f"/v1/rules/{rule['id']}").status_code == 404
