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
    # Sandbox mode allows reset and threshold changes from the web app.
    sandbox: bool = os.getenv("SANDBOX", "on").lower() == "on"


settings = Settings()
