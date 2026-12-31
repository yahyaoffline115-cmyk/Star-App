"""Train Star's fraud model on the Kaggle credit card dataset (mlg-ulb/creditcardfraud).

    python ml/train.py --data data/creditcard.csv --out model

What it does, in order:
1. Sorts the 284,807 transactions by time and splits them 70/15/15 into train,
   validation and test. Splitting by time, not at random, means the model is always
   judged on payments that happened after the ones it learned from, like in real life.
2. Trains a logistic regression baseline and a LightGBM model.
3. Picks the review threshold on the validation set (best F1), never on test.
4. Reports precision-recall AUC, ROC AUC, catch rate and flag accuracy on the test set.
5. Saves the model, its metrics, and a replay set of test transactions for the live stream.
"""

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, precision_recall_curve, roc_auc_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.scoring import FEATURES, SIGNALS  # noqa: E402

REQUIRED = ["Time", *SIGNALS, "Amount", "Class"]


def build_features(df: pd.DataFrame) -> pd.DataFrame:
    out = df[SIGNALS + ["Amount"]].astype("float64").copy()
    out["Hour"] = (df["Time"] % 86400) / 3600
    return out[FEATURES]


def at_threshold(y: np.ndarray, p: np.ndarray, amounts: np.ndarray, t: float) -> dict:
    flag = p >= t
    tp = int(np.sum(flag & (y == 1)))
    fp = int(np.sum(flag & (y == 0)))
    fn = int(np.sum(~flag & (y == 1)))
    tn = int(np.sum(~flag & (y == 0)))
    fraud_dollars = float(amounts[y == 1].sum())
    caught_dollars = float(amounts[flag & (y == 1)].sum())
    return {
        "threshold": round(float(t), 6),
        "catch_rate": round(tp / max(1, tp + fn), 4),
        "flag_accuracy": round(tp / max(1, tp + fp), 4),
        "caught": tp,
        "missed": fn,
        "false_alarms": fp,
        "true_negatives": tn,
        "false_alarm_rate": round(fp / max(1, fp + tn), 6),
        "fraud_dollars_caught": round(caught_dollars / max(1e-9, fraud_dollars), 4),
    }


def best_f1_threshold(y: np.ndarray, p: np.ndarray) -> float:
    precision, recall, thresholds = precision_recall_curve(y, p)
    f1 = 2 * precision[:-1] * recall[:-1] / np.clip(precision[:-1] + recall[:-1], 1e-12, None)
    return float(thresholds[int(np.nanargmax(f1))])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--out", default=Path(__file__).resolve().parent.parent / "model", type=Path)
    parser.add_argument("--replay-legit", type=int, default=6000, help="normal test payments kept for the live replay")
    parser.add_argument("--stand-in", action="store_true", help="mark the model as trained on fake test data")
    args = parser.parse_args()

    df = pd.read_csv(args.data)
    missing = [c for c in REQUIRED if c not in df.columns]
    if missing:
        sys.exit(f"Not the expected dataset: missing columns {missing}")
    df = df.reset_index().rename(columns={"index": "row"}).sort_values(["Time", "row"]).reset_index(drop=True)
    n = len(df)
    cut_train, cut_valid = int(n * 0.70), int(n * 0.85)
    parts = {"train": df.iloc[:cut_train], "valid": df.iloc[cut_train:cut_valid], "test": df.iloc[cut_valid:]}
    X = {k: build_features(v) for k, v in parts.items()}
    y = {k: v["Class"].to_numpy().astype(int) for k, v in parts.items()}
    amounts = {k: v["Amount"].to_numpy() for k, v in parts.items()}
    print(f"{n:,} transactions, {int(df['Class'].sum()):,} frauds")
    for k in parts:
        print(f"  {k:5s} {len(parts[k]):7,} rows  {int(y[k].sum()):4d} frauds")

    # Baseline: logistic regression on scaled features.
    baseline = make_pipeline(StandardScaler(), LogisticRegression(max_iter=3000, class_weight="balanced"))
    baseline.fit(X["train"], y["train"])
    b_valid = baseline.predict_proba(X["valid"])[:, 1]
    b_test = baseline.predict_proba(X["test"])[:, 1]
    b_threshold = best_f1_threshold(y["valid"], b_valid)
    baseline_report = {
        "pr_auc": round(float(average_precision_score(y["test"], b_test)), 4),
        "roc_auc": round(float(roc_auc_score(y["test"], b_test)), 4),
        **at_threshold(y["test"], b_test, amounts["test"], b_threshold),
    }

    # LightGBM, stopped early on validation precision-recall AUC.
    pos = max(1, int(y["train"].sum()))
    neg = len(y["train"]) - pos
    params = {
        "objective": "binary",
        "metric": "average_precision",
        "learning_rate": 0.03,
        "num_leaves": 31,
        "min_child_samples": 40,
        "feature_fraction": 0.8,
        "bagging_fraction": 0.8,
        "bagging_freq": 1,
        "lambda_l2": 2.0,
        "scale_pos_weight": float(np.sqrt(neg / pos)),
        "verbose": -1,
        "seed": 7,
        "num_threads": 4,
    }
    dtrain = lgb.Dataset(X["train"], y["train"])
    dvalid = lgb.Dataset(X["valid"], y["valid"], reference=dtrain)
    booster = lgb.train(
        params,
        dtrain,
        num_boost_round=3000,
        valid_sets=[dvalid],
        callbacks=[lgb.early_stopping(200, verbose=False), lgb.log_evaluation(0)],
    )
    p_valid = booster.predict(X["valid"], num_iteration=booster.best_iteration)
    p_test = booster.predict(X["test"], num_iteration=booster.best_iteration)
    threshold = best_f1_threshold(y["valid"], p_valid)
    metrics = {
        "pr_auc": round(float(average_precision_score(y["test"], p_test)), 4),
        "roc_auc": round(float(roc_auc_score(y["test"], p_test)), 4),
        "valid_pr_auc": round(float(average_precision_score(y["valid"], p_valid)), 4),
        "trees": int(booster.best_iteration),
        **at_threshold(y["test"], p_test, amounts["test"], threshold),
    }
    gain = booster.feature_importance(importance_type="gain")
    importance = sorted(
        ({"feature": f, "share": round(float(g / gain.sum()), 4)} for f, g in zip(FEATURES, gain)),
        key=lambda d: -d["share"],
    )

    args.out.mkdir(parents=True, exist_ok=True)
    booster.save_model(str(args.out / "model.txt"), num_iteration=booster.best_iteration)

    # Replay set for the live stream: every fraud in the test split plus a sample of normal payments.
    test = parts["test"]
    frauds = test[test["Class"] == 1]
    legit = test[test["Class"] == 0].sample(min(args.replay_legit, int((test["Class"] == 0).sum())), random_state=7)
    replay = pd.concat([frauds, legit]).sort_values(["Time", "row"])
    replay[["row", *REQUIRED]].to_csv(args.out / "replay.csv", index=False)

    meta = {
        "name": "LightGBM",
        "stand_in": bool(args.stand_in),
        "data": (
            "Fake test data in the Kaggle format (not real transactions)"
            if args.stand_in
            else "Kaggle credit card fraud dataset (ULB Machine Learning Group): 284,807 real European card transactions from September 2013"
        ),
        "features": FEATURES,
        "threshold": threshold,
        "metrics": metrics,
        "baseline": {"name": "Logistic regression", **baseline_report},
        "importance": importance,
        "split": {k: {"rows": int(len(v)), "frauds": int(y[k].sum())} for k, v in parts.items()},
        "trained_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    (args.out / "meta.json").write_text(json.dumps(meta, indent=2))

    print("\nTest set (the last 15% of time, never seen in training or threshold picking)")
    print(f"  LightGBM            PR-AUC {metrics['pr_auc']:.3f}  ROC-AUC {metrics['roc_auc']:.3f}  "
          f"catches {metrics['catch_rate']:.0%}  flag accuracy {metrics['flag_accuracy']:.0%}")
    print(f"  Logistic baseline   PR-AUC {baseline_report['pr_auc']:.3f}  ROC-AUC {baseline_report['roc_auc']:.3f}  "
          f"catches {baseline_report['catch_rate']:.0%}  flag accuracy {baseline_report['flag_accuracy']:.0%}")
    print(f"  Threshold {threshold:.4f}, {metrics['trees']} trees. Replay set: {len(replay):,} rows, {len(frauds)} frauds.")


if __name__ == "__main__":
    main()
