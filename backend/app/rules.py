"""Fraud rules: plain conditions checked next to the model, like Stripe Radar rules.

A rule is a list of clauses that must all match, and an action:
- block: decline the payment outright.
- allow: post it even if the model would hold it.
- review: hold it for a person, whatever the model says.

When several rules match, block wins, then allow, then review. When none match, the
model's score and the review threshold decide.
"""

from dataclasses import dataclass

FIELDS = {
    "amount": {"label": "Amount ($)", "kind": "number"},
    "risk": {"label": "Risk score", "kind": "number"},
    "hour": {"label": "Hour of day", "kind": "number"},
    "merchant": {"label": "Merchant", "kind": "merchant"},
}
NUMBER_OPS = (">", ">=", "<", "<=")
MERCHANT_OPS = ("is", "is not")
ACTIONS = ("block", "allow", "review")
PRECEDENCE = {"block": 0, "allow": 1, "review": 2}
MAX_RULES = 20
MAX_CLAUSES = 3

# What each action does to a payment, and the reason recorded on it.
OUTCOME = {
    "block": ("decline", "blocked_by_rule"),
    "allow": ("post", "allowed_by_rule"),
    "review": ("hold", "rule_review"),
}


class RuleError(ValueError):
    pass


@dataclass(frozen=True)
class CompiledRule:
    id: int
    name: str
    action: str
    clauses: tuple


def validate(action: str, clauses: list[dict], merchants: set[str]) -> list[dict]:
    """Check a rule from the outside world and return its clauses in a clean form."""
    if action not in ACTIONS:
        raise RuleError(f"Action must be one of: {', '.join(ACTIONS)}")
    if not clauses or len(clauses) > MAX_CLAUSES:
        raise RuleError(f"A rule needs 1 to {MAX_CLAUSES} conditions")
    clean = []
    for c in clauses:
        field, op, value = c.get("field"), c.get("op"), c.get("value")
        if field not in FIELDS:
            raise RuleError(f"Unknown field: {field}")
        if FIELDS[field]["kind"] == "merchant":
            if op not in MERCHANT_OPS:
                raise RuleError("Merchant conditions use 'is' or 'is not'")
            if value not in merchants:
                raise RuleError("Unknown merchant")
            clean.append({"field": field, "op": op, "value": value})
            continue
        if op not in NUMBER_OPS:
            raise RuleError(f"Use one of {' '.join(NUMBER_OPS)} for {FIELDS[field]['label'].lower()}")
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise RuleError(f"{FIELDS[field]['label']} needs a number") from None
        limits = {"amount": (0, 1_000_000), "risk": (0, 100), "hour": (0, 24)}[field]
        if not limits[0] <= number <= limits[1]:
            raise RuleError(f"{FIELDS[field]['label']} must be between {limits[0]:g} and {limits[1]:g}")
        clean.append({"field": field, "op": op, "value": number})
    return clean


def describe(clauses: list[dict], names: dict[str, str]) -> str:
    parts = []
    for c in clauses:
        label = FIELDS[c["field"]]["label"].lower()
        if c["field"] == "merchant":
            parts.append(f"merchant {c['op']} {names.get(c['value'], c['value'])}")
        elif c["field"] == "amount":
            parts.append(f"amount {c['op']} ${c['value']:,.2f}".replace(".00", ""))
        else:
            parts.append(f"{label} {c['op']} {c['value']:g}")
    return " and ".join(parts)


def _match(clause: dict, facts: dict) -> bool:
    actual, op, value = facts[clause["field"]], clause["op"], clause["value"]
    if op == "is":
        return actual == value
    if op == "is not":
        return actual != value
    return {">": actual > value, ">=": actual >= value, "<": actual < value, "<=": actual <= value}[op]


def evaluate(rules: list[CompiledRule], facts: dict) -> CompiledRule | None:
    """The rule that decides this payment, or None to leave it to the model."""
    hits = [r for r in rules if all(_match(c, facts) for c in r.clauses)]
    if not hits:
        return None
    return min(hits, key=lambda r: (PRECEDENCE[r.action], r.id))


DEFAULT_RULES = [
    ("Review purchases over $2,000", "review", [{"field": "amount", "op": ">", "value": 2000.0}], True),
    (
        "Block very risky payments over $500",
        "block",
        [{"field": "risk", "op": ">=", "value": 90.0}, {"field": "amount", "op": ">", "value": 500.0}],
        True,
    ),
    (
        "Allow coffee under $15",
        "allow",
        [{"field": "merchant", "op": "is", "value": "m_coffee"}, {"field": "amount", "op": "<", "value": 15.0}],
        False,
    ),
]
