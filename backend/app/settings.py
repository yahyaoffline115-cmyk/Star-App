"""Configuration, read once from environment variables."""

import os
from dataclasses import dataclass, field
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent


def _list(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    # Postgres in production (Neon), SQLite file for local development and tests.
    database_url: str = os.getenv("DATABASE_URL", f"sqlite:///{BACKEND_DIR / 'star.db'}")
    # Where the trained model, its metadata and the replay set live.
    model_dir: Path = Path(os.getenv("MODEL_DIR", str(BACKEND_DIR / "model")))
    # Browsers allowed to call the API.
    cors_origins: list[str] = field(
        default_factory=lambda: _list(os.getenv("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"))
    )
    # Live traffic: real held-out transactions replayed as new payments.
    replay_enabled: bool = os.getenv("REPLAY", "on").lower() == "on"
    replay_per_second: float = float(os.getenv("REPLAY_PER_SECOND", "1.2"))
    # The public sandbox starts fresh after this many card payments, so a free database never
    # fills up. 0 turns the limit off. Outside the sandbox nothing is ever wiped.
    max_payments: int = int(os.getenv("MAX_PAYMENTS", "50000"))
    # Sandbox mode allows reset and threshold changes from the web app.
    sandbox: bool = os.getenv("SANDBOX", "on").lower() == "on"
    # The built dashboard (npm run build). When it exists, the API serves it from the same address.
    web_dir: Path = Path(os.getenv("WEB_DIR", str(BACKEND_DIR.parent / "frontend" / "dist")))
    # A fraud that gets through comes back as a chargeback. In real life that takes weeks;
    # the sandbox waits this many seconds. The merchant also pays a fee per chargeback.
    chargeback_after_seconds: float = float(os.getenv("CHARGEBACK_AFTER_SECONDS", "30"))
    chargeback_fee_cents: int = int(os.getenv("CHARGEBACK_FEE_CENTS", "1500"))
    # Webhooks to the demo merchant servers, which this same server hosts at /demo/merchants.
    webhooks_enabled: bool = os.getenv("WEBHOOKS", "on").lower() == "on"
    webhook_base_url: str = os.getenv("WEBHOOK_BASE_URL", f"http://127.0.0.1:{os.getenv('PORT', '8000')}")


settings = Settings()
