"""Entraînement hors-ligne du modèle RandomForestRegressor multi-fréquences C1 (+15 min)."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import joblib
import numpy as np
import pandas as pd
import sklearn
from sklearn.ensemble import RandomForestRegressor
from sklearn.metrics import mean_absolute_error, r2_score, root_mean_squared_error

from DHT.ml_features_c1 import (
    DEFAULT_FREQUENCY_MINUTES,
    EXCLUDED_CSV_COLUMNS,
    FEATURE_NAMES,
    FREQUENCIES_MINUTES,
    HORIZON_MINUTES,
    STEP_SECONDS,
    TARGET_COLUMN,
    build_c1_training_dataframe,
)

DEFAULT_CSV_PATH = Path(r"C:\Users\pc\Downloads\cold_chain (1).csv")
DEFAULT_MODEL_PATH = Path(__file__).resolve().parent / "ml" / "rf_temp_15m_c1.joblib"

TRAIN_END = pd.Timestamp("2026-01-21 23:59:00")
VAL_START = pd.Timestamp("2026-01-22 01:10:00")
VAL_END = pd.Timestamp("2026-01-26 12:00:00")
TEST_START = pd.Timestamp("2026-01-26 13:11:00")
MIN_RAW_GAP_MINUTES = 35


def _raw_observation_set(split_df):
    return set(split_df["prev_ts"]) | set(split_df["Timestamp"]) | set(split_df["target_ts"])


def split_c1_chronologically(dataset):
    """Applique le découpage corrigé Train / Validation / Test avec séparation brute > 35 min."""
    train_df = dataset[dataset["Timestamp"] <= TRAIN_END].copy()
    val_df = dataset[(dataset["Timestamp"] >= VAL_START) & (dataset["Timestamp"] <= VAL_END)].copy()
    test_df = dataset[dataset["Timestamp"] >= TEST_START].copy()

    for name, split_df in (("Train", train_df), ("Validation", val_df), ("Test", test_df)):
        if split_df.empty:
            raise ValueError(f"Le sous-ensemble {name} est vide.")
        missing_freqs = set(FREQUENCIES_MINUTES) - set(split_df["freq_minutes"].unique())
        if missing_freqs:
            raise ValueError(f"Fréquences manquantes dans {name} : {sorted(missing_freqs)}")

    raw_sets = {
        "train": _raw_observation_set(train_df),
        "validation": _raw_observation_set(val_df),
        "test": _raw_observation_set(test_df),
    }

    for left, right in (("train", "validation"), ("validation", "test"), ("train", "test")):
        overlap = raw_sets[left] & raw_sets[right]
        if overlap:
            raise AssertionError(f"Chevauchement brut détecté entre {left} et {right} : {len(overlap)} points.")
        gap_minutes = (min(raw_sets[right]) - max(raw_sets[left])).total_seconds() / 60.0
        if gap_minutes <= MIN_RAW_GAP_MINUTES:
            raise AssertionError(
                f"Séparation brute insuffisante entre {left} et {right} : {gap_minutes:.1f} min <= {MIN_RAW_GAP_MINUTES} min."
            )

    gap_info = {
        "train_to_val_raw_gap_minutes": round((min(raw_sets["validation"]) - max(raw_sets["train"])).total_seconds() / 60.0, 2),
        "val_to_test_raw_gap_minutes": round((min(raw_sets["test"]) - max(raw_sets["validation"])).total_seconds() / 60.0, 2),
        "train_to_test_raw_gap_minutes": round((min(raw_sets["test"]) - max(raw_sets["train"])).total_seconds() / 60.0, 2),
    }
    return train_df, val_df, test_df, gap_info


def compute_train_frequency_weights(train_df, frequencies=FREQUENCIES_MINUTES):
    """Calcule sample_weight uniquement sur Train avec 25 % du poids total par fréquence."""
    n_train = len(train_df)
    n_freqs = len(frequencies)
    weights_by_freq = {}
    for freq in frequencies:
        count_f = int((train_df["freq_minutes"] == freq).sum())
        if count_f == 0:
            raise ValueError(f"Aucun échantillon d'entraînement pour la fréquence {freq} min.")
        weights_by_freq[int(freq)] = float(n_train / (n_freqs * count_f))

    sample_weights = train_df["freq_minutes"].map(weights_by_freq).to_numpy(dtype=float)

    for freq in frequencies:
        mask = train_df["freq_minutes"] == freq
        share = float(sample_weights[mask].sum() / sample_weights.sum())
        if not np.isclose(share, 1.0 / n_freqs, atol=1e-9):
            raise AssertionError(f"Part de poids invalide pour {freq} min : {share}")

    return sample_weights, weights_by_freq


def compute_regression_metrics(y_true, y_pred):
    return {
        "mae": round(float(mean_absolute_error(y_true, y_pred)), 4),
        "rmse": round(float(root_mean_squared_error(y_true, y_pred)), 4),
        "r2": round(float(r2_score(y_true, y_pred)), 4),
    }


def evaluate_by_frequency(split_df, y_pred):
    """Évalue séparément chaque fréquence, la moyenne macro (25%/freq) et le global pondéré."""
    eval_df = split_df[["freq_minutes", "temperature_t", TARGET_COLUMN]].copy()
    eval_df["y_pred"] = np.asarray(y_pred, dtype=float)

    by_freq = {}
    persistence_by_freq = {}
    comparison_by_freq = {}

    for freq in FREQUENCIES_MINUTES:
        sub = eval_df[eval_df["freq_minutes"] == freq]
        key = f"{freq}min"
        rf_m = compute_regression_metrics(sub[TARGET_COLUMN], sub["y_pred"])
        ps_m = compute_regression_metrics(sub[TARGET_COLUMN], sub["temperature_t"])
        gain_pct = round(((ps_m["mae"] - rf_m["mae"]) / ps_m["mae"]) * 100.0, 2)
        by_freq[key] = {"rows": int(len(sub)), **rf_m}
        persistence_by_freq[key] = {"rows": int(len(sub)), **ps_m}
        comparison_by_freq[key] = {
            "rf_mae": rf_m["mae"],
            "persistence_mae": ps_m["mae"],
            "mae_reduction": round(ps_m["mae"] - rf_m["mae"], 4),
            "mae_gain_pct": gain_pct,
        }

    overall_rf = {"rows": int(len(eval_df)), **compute_regression_metrics(eval_df[TARGET_COLUMN], eval_df["y_pred"])}
    overall_ps = {"rows": int(len(eval_df)), **compute_regression_metrics(eval_df[TARGET_COLUMN], eval_df["temperature_t"])}

    macro_rf = {
        "mae": round(float(np.mean([by_freq[f"{f}min"]["mae"] for f in FREQUENCIES_MINUTES])), 4),
        "rmse": round(float(np.mean([by_freq[f"{f}min"]["rmse"] for f in FREQUENCIES_MINUTES])), 4),
        "r2": round(float(np.mean([by_freq[f"{f}min"]["r2"] for f in FREQUENCIES_MINUTES])), 4),
    }
    macro_ps = {
        "mae": round(float(np.mean([persistence_by_freq[f"{f}min"]["mae"] for f in FREQUENCIES_MINUTES])), 4),
        "rmse": round(float(np.mean([persistence_by_freq[f"{f}min"]["rmse"] for f in FREQUENCIES_MINUTES])), 4),
        "r2": round(float(np.mean([persistence_by_freq[f"{f}min"]["r2"] for f in FREQUENCIES_MINUTES])), 4),
    }

    return {
        "by_frequency": by_freq,
        "macro_average": macro_rf,
        "overall_pooled": overall_rf,
        "persistence_by_frequency": persistence_by_freq,
        "persistence_macro_average": macro_ps,
        "persistence_overall_pooled": overall_ps,
        "comparison_by_frequency": comparison_by_freq,
    }


def _split_summary(split_df):
    raw_set = _raw_observation_set(split_df)
    counts = {f"{int(f)}min": int((split_df["freq_minutes"] == f).sum()) for f in FREQUENCIES_MINUTES}
    return {
        "rows": int(len(split_df)),
        "counts_by_frequency": counts,
        "t_start": split_df["Timestamp"].min().isoformat(),
        "t_end": split_df["Timestamp"].max().isoformat(),
        "raw_start": min(raw_set).isoformat(),
        "raw_end": max(raw_set).isoformat(),
    }


def train_and_evaluate_c1(csv_path=DEFAULT_CSV_PATH, model_path=DEFAULT_MODEL_PATH):
    raw_df = pd.read_csv(csv_path)
    dataset = build_c1_training_dataframe(raw_df)

    forbidden_used = set(FEATURE_NAMES).intersection(EXCLUDED_CSV_COLUMNS)
    if forbidden_used:
        raise AssertionError(f"Colonnes interdites détectées dans FEATURE_NAMES : {forbidden_used}")

    train_df, val_df, test_df, gap_info = split_c1_chronologically(dataset)
    sample_weights, weights_by_freq = compute_train_frequency_weights(train_df)

    X_train, y_train = train_df[FEATURE_NAMES], train_df[TARGET_COLUMN]
    X_val = val_df[FEATURE_NAMES]
    X_test = test_df[FEATURE_NAMES]

    candidate_configs = [
        {"n_estimators": 100, "max_depth": 10, "min_samples_leaf": 10, "random_state": 42, "n_jobs": -1},
        {"n_estimators": 150, "max_depth": 12, "min_samples_leaf": 5, "random_state": 42, "n_jobs": -1},
        {"n_estimators": 150, "max_depth": 14, "min_samples_leaf": 5, "random_state": 42, "n_jobs": -1},
        {"n_estimators": 200, "max_depth": 12, "min_samples_leaf": 8, "random_state": 42, "n_jobs": -1},
        {"n_estimators": 200, "max_depth": 16, "min_samples_leaf": 3, "random_state": 42, "n_jobs": -1},
    ]

    best_model = None
    best_params = None
    best_val_eval = None
    validation_trials = []

    # Sélection des hyperparamètres exclusivement sur Validation (Test non touché)
    for params in candidate_configs:
        model = RandomForestRegressor(**params)
        model.fit(X_train, y_train, sample_weight=sample_weights)
        val_pred = model.predict(X_val)
        val_eval = evaluate_by_frequency(val_df, val_pred)
        validation_trials.append(
            {
                "params": params,
                "macro_mae": val_eval["macro_average"]["mae"],
                "macro_rmse": val_eval["macro_average"]["rmse"],
                "macro_r2": val_eval["macro_average"]["r2"],
                "by_frequency": val_eval["by_frequency"],
            }
        )
        if best_val_eval is None or val_eval["macro_average"]["mae"] < best_val_eval["macro_average"]["mae"]:
            best_model = model
            best_params = params
            best_val_eval = val_eval

    # Évaluation finale unique sur Test après figement des hyperparamètres
    train_eval = evaluate_by_frequency(train_df, best_model.predict(X_train))
    test_eval = evaluate_by_frequency(test_df, best_model.predict(X_test))

    model_path = Path(model_path)
    model_path.parent.mkdir(parents=True, exist_ok=True)

    splits_meta = {
        "train": _split_summary(train_df),
        "validation": _split_summary(val_df),
        "test": _split_summary(test_df),
    }

    artifact = {
        "model": best_model,
        "model_type": "RandomForestRegressor",
        "protocol": "C1_multi_frequency",
        "feature_names": list(FEATURE_NAMES),
        "excluded_columns": list(EXCLUDED_CSV_COLUMNS),
        "target_column": TARGET_COLUMN,
        "frequencies_minutes": list(FREQUENCIES_MINUTES),
        "default_frequency_minutes": DEFAULT_FREQUENCY_MINUTES,
        "step_seconds": STEP_SECONDS,
        "horizon_minutes": HORIZON_MINUTES,
        "split_boundaries": {
            "train_end": TRAIN_END.isoformat(),
            "val_start": VAL_START.isoformat(),
            "val_end": VAL_END.isoformat(),
            "test_start": TEST_START.isoformat(),
            "min_raw_gap_minutes": MIN_RAW_GAP_MINUTES,
        },
        "raw_gaps": gap_info,
        "sample_weights_by_frequency": {f"{k}min": v for k, v in weights_by_freq.items()},
        "is_synthetic_trained": True,
        "dataset_rows_raw": int(len(raw_df)),
        "dataset_rows_usable": int(len(dataset)),
        "dataset_rows_excluded_in_buffers": int(len(dataset) - (len(train_df) + len(val_df) + len(test_df))),
        "splits": splits_meta,
        "model_params": best_params,
        "metrics": {
            "train": train_eval,
            "validation": best_val_eval,
            "test": test_eval,
        },
        "validation_trials": validation_trials,
        "sklearn_version": sklearn.__version__,
        "pandas_version": pd.__version__,
        "numpy_version": np.__version__,
        "joblib_version": joblib.__version__,
        "trained_at": datetime.now(timezone.utc).isoformat(),
    }

    joblib.dump(artifact, model_path, compress=3)

    reloaded = joblib.load(model_path)
    if reloaded["feature_names"] != list(FEATURE_NAMES):
        raise AssertionError("L'ordre des feature_names diffère après rechargement joblib.")

    sample_X = X_test.iloc[:50]
    pred_before = best_model.predict(sample_X)
    pred_after = reloaded["model"].predict(sample_X)
    if not np.allclose(pred_before, pred_after):
        raise AssertionError("Les prédictions diffèrent après rechargement joblib.")

    return {
        "model_path": str(model_path),
        "model_size_bytes": model_path.stat().st_size,
        "feature_names": reloaded["feature_names"],
        "frequencies_minutes": reloaded["frequencies_minutes"],
        "default_frequency_minutes": reloaded["default_frequency_minutes"],
        "raw_gaps": gap_info,
        "sample_weights_by_frequency": artifact["sample_weights_by_frequency"],
        "splits": splits_meta,
        "best_params": best_params,
        "validation_trials": validation_trials,
        "metrics": artifact["metrics"],
        "reload_verified": True,
    }


def main():
    parser = argparse.ArgumentParser(description="Entraînement RandomForestRegressor C1 multi-fréquences (+15 min)")
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV_PATH)
    parser.add_argument("--out", type=Path, default=DEFAULT_MODEL_PATH)
    args = parser.parse_args()

    summary = train_and_evaluate_c1(csv_path=args.csv, model_path=args.out)
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
