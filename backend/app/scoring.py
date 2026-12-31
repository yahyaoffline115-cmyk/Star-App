"""The fraud check: a LightGBM model trained on real card transactions.

Each score comes with reasons. LightGBM can split any single prediction into how much
each feature pushed it up or down (SHAP values), so the top pushes are the reasons.
"""

import json
import math
import threading
from pathlib import Path

import lightgbm as lgb
import numpy as np

SIGNALS = [f"V{i}" for i in range(1, 29)]
FEATURES = SIGNALS + ["Amount", "Hour"]


def engineer(row: dict) -> dict:
    """Turn a raw dataset row (Time, V1..V28, Amount) into model features."""
    feats = {name: float(row[name]) for name in SIGNALS}
    feats["Amount"] = float(row["Amount"])
    # Time counts seconds from the first transaction; the hour of day is what generalizes.
    feats["Hour"] = round((float(row["Time"]) % 86400) / 3600, 4)
    return feats


class Scorer:
    def __init__(self, model_dir: Path):
        self.meta = json.loads((model_dir / "meta.json").read_text())
        self.features: list[str] = self.meta["features"]
        self.default_threshold: float = float(self.meta["threshold"])
        self.booster = lgb.Booster(model_file=str(model_dir / "model.txt"))
        self._lock = threading.Lock()

    def score(self, feats: dict) -> tuple[float, list[dict]]:
        """Return the fraud probability and the four features that moved it most."""
        x = np.array([[feats[name] for name in self.features]], dtype=np.float64)
        with self._lock:
            contrib = self.booster.predict(x, pred_contrib=True, num_threads=1)[0]
        # Contributions plus the base value add up to the model's raw (log-odds) output.
        prob = 1.0 / (1.0 + math.exp(-float(contrib.sum())))
        pushes = contrib[:-1]
        top = np.argsort(-np.abs(pushes))[:4]
        reasons = [
            {"feature": self.features[i], "value": round(float(x[0][i]), 4), "impact": round(float(pushes[i]), 4)}
            for i in top
        ]
        return prob, reasons
