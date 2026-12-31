"""Fake data in the Kaggle dataset's exact format, for tests and for running Star before the
real file is available. It is NOT real transactions and its metrics mean nothing.

    python ml/make_fixture.py --rows 40000 --out tests/fixture.csv
"""

import argparse
from pathlib import Path

import numpy as np
import pandas as pd


def make(rows: int, fraud_rate: float = 0.006, seed: int = 11) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    y = (rng.random(rows) < fraud_rate).astype(int)
    v = rng.normal(0, 1, size=(rows, 28))
    # Fraud shifts a handful of signals, loosely like the real data does.
    shifts = {13: -4.0, 11: -3.0, 16: -3.0, 9: -2.5, 3: 2.0, 2: -2.0}
    for col, shift in shifts.items():
        v[y == 1, col] += shift + rng.normal(0, 1.2, size=int(y.sum()))
    amount = np.round(np.exp(rng.normal(3.5, 1.2, rows)), 2)
    amount[y == 1] = np.round(np.exp(rng.normal(4.2, 1.4, int(y.sum()))), 2)
    df = pd.DataFrame(v, columns=[f"V{i}" for i in range(1, 29)])
    df.insert(0, "Time", np.sort(rng.uniform(0, 172_800, rows)).round())
    df["Amount"] = amount
    df["Class"] = y
    return df


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=40_000)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    make(args.rows).to_csv(args.out, index=False)
    print(f"wrote {args.rows:,} fake rows to {args.out}")
