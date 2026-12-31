import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
_tmp = tempfile.mkdtemp(prefix="star-test-")


def _ensure_stand_in_model() -> None:
    """Tests run on a small model trained on fake data, built on first run (about 10 seconds)."""
    if (HERE / "model_fixture" / "model.txt").exists():
        return
    ml = HERE.parent / "ml"
    subprocess.run([sys.executable, str(ml / "make_fixture.py"), "--rows", "20000", "--out", str(HERE / "fixture.csv")], check=True)
    subprocess.run(
        [sys.executable, str(ml / "train.py"), "--data", str(HERE / "fixture.csv"), "--out", str(HERE / "model_fixture"),
         "--replay-legit", "1500", "--stand-in"],
        check=True,
    )


_ensure_stand_in_model()

# Point the app at a throwaway database and the stand-in model before it is imported.
# Set STAR_TEST_DATABASE_URL to run the same tests against Postgres (CI does).
os.environ["DATABASE_URL"] = os.environ.get("STAR_TEST_DATABASE_URL", f"sqlite:///{_tmp}/test.db")
os.environ["MODEL_DIR"] = str(HERE / "model_fixture")
os.environ["REPLAY"] = "off"
os.environ["WEBHOOKS"] = "off"
os.environ["SANDBOX"] = "on"
sys.path.insert(0, str(HERE.parent))

import pytest  # noqa: E402

from app.db import Base, SessionLocal, engine, init_db  # noqa: E402
from app.service import Engine  # noqa: E402
from app.settings import settings  # noqa: E402


@pytest.fixture()
def star():
    """A fresh ledger with seeded accounts, the default rules and the stand-in model."""
    Base.metadata.drop_all(engine)
    init_db()
    eng = Engine(SessionLocal, settings.model_dir, chargeback_after_seconds=30, chargeback_fee_cents=1500)
    eng.start()
    return eng
