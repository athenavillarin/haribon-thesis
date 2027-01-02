"""
compare_imputation.py
=====================
Scores every model with and without imputation of missing environmental data,
on the same splits, test rows and labels.

With imputation (the thesis pipeline): NDVI is linearly interpolated between
satellite scenes (done when the dataset was extracted), then remaining short
gaps are forward-filled and longer gaps take the site's training-period
monthly mean.

Without imputation, no value is estimated from the site, season or nearby days:
  raw-input models         NDVI uses only the observed scenes (NDVI_raw), and
                           missing values are set to one constant per feature (its
                           training mean), with an extra 0/1 input marking them as
                           missing for features that have gaps in training (NDVI)
  anomaly-feature models   rolling means use only the days that have data

xgboost_native_raw is a side check in which XGBoost keeps the missing values
and handles them itself instead.

Raw-input models are trained once per seed in SEEDS and their metrics averaged.
Anomaly-feature deep models average the predictions of their seeds, as in
train_dl_anomaly.py. They are trained once when both versions of the training
data are identical, and that model is scored on both versions of the test data.

Every finished job is cached under saved_model/imputation/, so an interrupted
run continues where it stopped. Pass --fresh after changing data or code.

Usage:
    cd evaluation
    python compare_imputation.py
    python compare_imputation.py --splits 1 --workers 2

Output:
    results/imputation_comparison_per_split.csv
    results/imputation_comparison_summary.csv
    results/imputation_comparison_seeds.csv
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from functools import lru_cache
from multiprocessing import get_context
from pathlib import Path

THREADS_PER_WORKER = 2
if __name__ != "__main__":
    for var in ("OMP_NUM_THREADS", "TF_NUM_INTRAOP_THREADS", "TF_NUM_INTEROP_THREADS"):
        os.environ.setdefault(var, str(THREADS_PER_WORKER))
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import retrain_leakfree as raw  # noqa: E402
import train_dl_anomaly as anomaly  # noqa: E402
from baselines import METRIC_COLS, baseline_scores, build_test_frame, score_split  # noqa: E402
from ensemble_data import FEATURES, SPLITS, load_and_prepare  # noqa: E402
from features import build_features, load_daily, load_grid  # noqa: E402

RESULTS_DIR = _THIS_DIR / "results"
CACHE_DIR = _THIS_DIR / "saved_model" / "imputation"
ARMS = {"with": True, "without": False}
SEEDS = (42, 0, 1)
RAW_MODELS = ["xgboost", "lstm", "gru", "transformer"]
PAPER_METRICS = ["pooled_auc", "per_site_auc", "precision", "recall", "f1"]
CONFIGS = {cfg["split_num"]: cfg for cfg in SPLITS}


def mark_missing(s):
    """Replace NaN with the feature's training mean and append a 0/1 input per feature that has gaps in training."""
    gaps = np.isnan(s.X_raw_train).any(axis=(0, 1))
    for name in ("X", "X_raw"):
        train, test = getattr(s, f"{name}_train"), getattr(s, f"{name}_test")
        mean = np.nanmean(train, axis=(0, 1), dtype=np.float64).astype(np.float32)
        for part, x in (("train", train), ("test", test)):
            missing = np.isnan(x)
            filled = np.where(missing, mean, x)
            setattr(s, f"{name}_{part}", np.concatenate([filled, missing[..., gaps].astype(np.float32)], axis=-1))
    return s


@lru_cache(maxsize=1)
def raw_split(split: int, arm: str):
    grid = load_grid()
    if not ARMS[arm]:
        grid["NDVI_daily"] = grid["NDVI_raw"]
    return raw.build_sequences(grid, CONFIGS[split], impute=ARMS[arm])


@lru_cache(maxsize=1)
def anomaly_split(split: int):
    cfg, daily = CONFIGS[split], load_daily()
    feats = {arm: build_features(daily, cfg["train_end"], keep_unlabeled=True, impute=impute)
             for arm, impute in ARMS.items()}
    return feats, {arm: anomaly.build_windows(f, cfg) for arm, f in feats.items()}


def seed_everything(seed: int) -> None:
    import tensorflow as tf
    import torch
    tf.keras.utils.set_random_seed(seed)
    torch.manual_seed(seed)


def run_raw(split: int, model: str, arm: str, seed: int) -> dict[str, np.ndarray]:
    s = raw_split(split, arm)
    raw.SEED = seed
    raw.MODEL_DIR = CACHE_DIR / "weights" / f"{model}_{arm}_seed{seed}"
    if arm == "without" and model != "xgboost":
        s = mark_missing(type(s)(**vars(s)))
    if model.startswith("xgboost"):
        return {arm: raw.train_xgboost(s)}
    seed_everything(seed)
    return {arm: raw.train_rnn(s, model) if model in ("lstm", "gru") else raw.train_transformer(s)}


def run_anomaly(split: int, model: str, seed: int) -> dict[str, np.ndarray]:
    feats, windows = anomaly_split(split)
    if model == "env_model":
        return {arm: anomaly.env_model_scores(feats[arm], windows[arm]) for arm in ARMS}
    fitted = {"with": anomaly.fit_dl(windows["with"], model, seed)}
    same_training = all(np.array_equal(getattr(windows["with"], k), getattr(windows["without"], k))
                        for k in ("X_train", "y_train", "w_train"))
    fitted["without"] = fitted["with"] if same_training else anomaly.fit_dl(windows["without"], model, seed)
    return {arm: fitted[arm].predict(windows[arm].X_test, verbose=0).ravel() for arm in ARMS}


def job_path(job: tuple) -> Path:
    return CACHE_DIR / ("_".join(str(part) for part in job) + ".npz")


def run_job(job: tuple) -> tuple[tuple, float]:
    start = time.time()
    family, *args = job
    scores = run_raw(*args) if family == "raw" else run_anomaly(*args)
    tmp = job_path(job).with_suffix(".tmp.npz")
    np.savez(tmp, **scores)
    tmp.replace(job_path(job))
    return job, time.time() - start


def list_jobs(splits: list[int]) -> list[tuple]:
    jobs = [("raw", sp, m, arm, seed) for m in ("transformer", "lstm", "gru", "xgboost")
            for sp in sorted(splits, reverse=True) for arm in ARMS for seed in SEEDS]
    jobs += [("raw", sp, "xgboost_marked", "without", seed) for sp in splits for seed in SEEDS]
    jobs += [("anomaly", sp, m, seed) for sp in splits for m in anomaly.DL_MODELS for seed in range(anomaly.N_SEEDS)]
    return jobs + [("anomaly", sp, "env_model", 0) for sp in splits]


def load_scores(split: int) -> dict[tuple[str, str, int], np.ndarray]:
    """Test predictions keyed by (model, arm, seed)."""
    scores = {}
    for arm in ARMS:
        for model in RAW_MODELS:
            for seed in SEEDS:
                trained = "xgboost_marked" if (model, arm) == ("xgboost", "without") else model
                scores[(f"{model}_raw", arm, seed)] = np.load(job_path(("raw", split, trained, arm, seed)))[arm]
        for model in anomaly.DL_MODELS:
            scores[(f"{model}_anomaly", arm, 0)] = np.mean(
                [np.load(job_path(("anomaly", split, model, seed)))[arm] for seed in range(anomaly.N_SEEDS)], axis=0)
        logistic = np.load(job_path(("anomaly", split, "env_model", 0)))[arm]
        deep = np.mean([scores[(f"{m}_anomaly", arm, 0)] for m in anomaly.DL_MODELS], axis=0)
        scores[("logistic_regression", arm, 0)] = logistic
        scores[("ensemble", arm, 0)] = (deep + logistic) / 2
        for seed in SEEDS:
            scores[("xgboost_native_raw", arm, seed)] = np.load(job_path(("raw", split, "xgboost", arm, seed)))[arm]
    return scores


def score(splits: list[int]) -> pd.DataFrame:
    labeled = load_and_prepare(imputation_method="hybrid_adaptive")
    records = []
    for split in splits:
        s, a = raw_split(split, "with"), anomaly_split(split)[1]["with"]
        for field in ("y_test", "dates_test", "locs_test"):
            if not np.array_equal(getattr(s, field), getattr(a, field)):
                raise ValueError(f"Split {split}: raw and anomaly test rows differ in {field}")
        frame = build_test_frame(labeled, s)
        scores = {("climatology", arm, 0): baseline_scores(labeled, s, frame)["climatology"] for arm in ARMS}
        scores.update(load_scores(split))
        for row in score_split(frame, scores):
            model, arm, seed = row.pop("model")
            records.append({"split": split, "model": model, "imputation": arm, "seed": seed, **row})
    return pd.DataFrame(records)


def report(records: pd.DataFrame) -> None:
    keys = ["model", "imputation"]
    per_split = records.groupby(["split"] + keys, sort=False)[METRIC_COLS + ["n_rows"]].mean().reset_index()
    per_split.to_csv(RESULTS_DIR / "imputation_comparison_per_split.csv", index=False)
    per_seed = records.groupby(keys + ["seed"], sort=False)[METRIC_COLS].mean().reset_index()
    per_seed.to_csv(RESULTS_DIR / "imputation_comparison_seeds.csv", index=False)

    means = per_split.groupby(keys, sort=False)[METRIC_COLS].mean().unstack("imputation")
    summary = pd.DataFrame({f"{m}_{arm}": means[(m, arm)] for m in METRIC_COLS for arm in ARMS})
    for m in METRIC_COLS:
        summary[f"{m}_change"] = summary[f"{m}_with"] - summary[f"{m}_without"]
    summary = summary.loc[records["model"].unique()]
    summary.round(4).to_csv(RESULTS_DIR / "imputation_comparison_summary.csv")
    pd.set_option("display.width", 220, "display.max_columns", 50)
    print(summary[[f"{m}_{k}" for m in PAPER_METRICS for k in ("with", "without", "change")]].round(3).T.to_string())


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare every model with and without imputation.")
    parser.add_argument("--splits", nargs="+", type=int, default=sorted(CONFIGS), choices=sorted(CONFIGS))
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--fresh", action="store_true", help="Discard cached jobs and retrain everything.")
    args = parser.parse_args()

    if args.fresh:
        shutil.rmtree(CACHE_DIR, ignore_errors=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    jobs = [job for job in list_jobs(args.splits) if not job_path(job).exists()]
    with ProcessPoolExecutor(args.workers, mp_context=get_context("spawn")) as pool:
        pending = [pool.submit(run_job, job) for job in jobs]
        for done, future in enumerate(as_completed(pending), 1):
            job, seconds = future.result()
            print(f"[{done}/{len(jobs)}] {' '.join(map(str, job))}  {seconds:.0f}s", flush=True)

    if args.splits == sorted(CONFIGS):
        report(score(args.splits))
    else:
        print(score(args.splits).round(3).to_string())


if __name__ == "__main__":
    main()
