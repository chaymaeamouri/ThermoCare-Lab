"""Script d'entraînement hors-ligne du modèle RandomForestRegressor à 15 minutes."""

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

from DHT.ml_features import (
    EXCLUDED_CSV_COLUMNS,
    FEATURE_NAMES,
    HORIZON_MINUTES,
    STEP_SECONDS,
    TARGET_COLUMN,
    WINDOW_MINUTES,
    build_training_dataframe,
)

DEFAULT_CSV_PATH = Path(r"C:\Users\pc\Downloads\cold_chain (1).csv")
DEFAULT_MODEL_PATH = Path(__file__).resolve().parent / "ml" / "rf_temp_15m.joblib"
BUFFER_GAP_ROWS = WINDOW_MINUTES + HORIZON_MINUTES  # 30 minutes d'isolation entre splits


def chronological_split(dataset, buffer_rows=BUFFER_GAP_ROWS):
    """Sépare chronologiquement en Train (70%), Validation (15%) et Test (15%) avec tampons."""
    n = len(dataset)
    train_end = int(n * 0.70)
    val_start = train_end + buffer_rows
    val_end = val_start + int(n * 0.15)
    test_start = val_end + buffer_rows

    train_df = dataset.iloc[:train_end].copy()
    val_df = dataset.iloc[val_start:val_end].copy()
    test_df = dataset.iloc[test_start:].copy()

    if train_df.empty or val_df.empty or test_df.empty:
        raise ValueError("Découpage chronologique invalide : un des sous-ensembles est vide.")

    # Vérification stricte anti-fuite temporelle
    if not (train_df["Timestamp"].max() < val_df["Timestamp"].min()):
        raise AssertionError("Chevauchement temporel Train / Validation détecté.")
    if not (val_df["Timestamp"].max() < test_df["Timestamp"].min()):
        raise AssertionError("Chevauchement temporel Validation / Test détecté.")

    return train_df, val_df, test_df


def evaluate_predictions(y_true, y_pred):
    return {
        "mae": round(float(mean_absolute_error(y_true, y_pred)), 4),
        "rmse": round(float(root_mean_squared_error(y_true, y_pred)), 4),
        "r2": round(float(r2_score(y_true, y_pred)), 4),
    }


def train_and_evaluate(csv_path=DEFAULT_CSV_PATH, model_path=DEFAULT_MODEL_PATH):
    raw_df = pd.read_csv(csv_path)
    dataset = build_training_dataframe(raw_df)

    # Vérification explicite qu'aucune colonne exclue n'est présente dans FEATURE_NAMES
    forbidden_used = set(FEATURE_NAMES).intersection(EXCLUDED_CSV_COLUMNS)
    if forbidden_used:
        raise AssertionError(f"Colonnes interdites détectées dans les features : {forbidden_used}")

    train_df, val_df, test_df = chronological_split(dataset)

    X_train, y_train = train_df[FEATURE_NAMES], train_df[TARGET_COLUMN]
    X_val, y_val = val_df[FEATURE_NAMES], val_df[TARGET_COLUMN]
    X_test, y_test = test_df[FEATURE_NAMES], test_df[TARGET_COLUMN]

    # Baseline naïve de persistance : prédit T(t + 15) = T(t)
    baseline_val = evaluate_predictions(y_val, val_df["temperature_t"])
    baseline_test = evaluate_predictions(y_test, test_df["temperature_t"])

    candidate_configs = [
        {"n_estimators": 100, "max_depth": 10, "min_samples_leaf": 10, "random_state": 42, "n_jobs": -1},
        {"n_estimators": 100, "max_depth": 14, "min_samples_leaf": 5, "random_state": 42, "n_jobs": -1},
        {"n_estimators": 150, "max_depth": 16, "min_samples_leaf": 3, "random_state": 42, "n_jobs": -1},
    ]

    best_model = None
    best_params = None
    best_val_metrics = None
    validation_trials = []

    for params in candidate_configs:
        model = RandomForestRegressor(**params)
        model.fit(X_train, y_train)
        val_pred = model.predict(X_val)
        val_metrics = evaluate_predictions(y_val, val_pred)
        validation_trials.append({"params": params, "metrics": val_metrics})
        if best_val_metrics is None or val_metrics["mae"] < best_val_metrics["mae"]:
            best_model = model
            best_params = params
            best_val_metrics = val_metrics

    train_metrics = evaluate_predictions(y_train, best_model.predict(X_train))
    test_metrics = evaluate_predictions(y_test, best_model.predict(X_test))

    model_path = Path(model_path)
    model_path.parent.mkdir(parents=True, exist_ok=True)

    artifact = {
        "model": best_model,
        "model_type": "RandomForestRegressor",
        "feature_names": list(FEATURE_NAMES),
        "excluded_columns": list(EXCLUDED_CSV_COLUMNS),
        "target_column": TARGET_COLUMN,
        "step_seconds": STEP_SECONDS,
        "window_minutes": WINDOW_MINUTES,
        "horizon_minutes": HORIZON_MINUTES,
        "buffer_gap_rows": BUFFER_GAP_ROWS,
        "is_synthetic_trained": True,
        "dataset_rows_raw": int(len(raw_df)),
        "dataset_rows_usable": int(len(dataset)),
        "splits": {
            "train": {
                "rows": int(len(train_df)),
                "start": train_df["Timestamp"].min().isoformat(),
                "end": train_df["Timestamp"].max().isoformat(),
            },
            "validation": {
                "rows": int(len(val_df)),
                "start": val_df["Timestamp"].min().isoformat(),
                "end": val_df["Timestamp"].max().isoformat(),
            },
            "test": {
                "rows": int(len(test_df)),
                "start": test_df["Timestamp"].min().isoformat(),
                "end": test_df["Timestamp"].max().isoformat(),
            },
        },
        "model_params": best_params,
        "metrics": {
            "train": train_metrics,
            "validation": best_val_metrics,
            "test": test_metrics,
        },
        "baseline_persistence": {
            "validation": baseline_val,
            "test": baseline_test,
        },
        "validation_trials": validation_trials,
        "sklearn_version": sklearn.__version__,
        "pandas_version": pd.__version__,
        "trained_at": datetime.now(timezone.utc).isoformat(),
    }

    joblib.dump(artifact, model_path, compress=3)

    # Vérification de rechargement et reproductibilité exacte
    reloaded = joblib.load(model_path)
    sample_X = X_test.iloc[:20]
    pred_before = best_model.predict(sample_X)
    pred_after = reloaded["model"].predict(sample_X)
    if not np.allclose(pred_before, pred_after):
        raise AssertionError("Les prédictions diffèrent après rechargement joblib.")

    summary = {
        "model_path": str(model_path),
        "model_size_bytes": model_path.stat().st_size,
        "feature_names": reloaded["feature_names"],
        "splits": artifact["splits"],
        "best_params": best_params,
        "metrics": artifact["metrics"],
        "baseline_persistence": artifact["baseline_persistence"],
        "validation_trials": validation_trials,
        "reload_verified": True,
    }
    return summary


def main():
    parser = argparse.ArgumentParser(description="Entraînement RandomForestRegressor Cold Chain (+15 min)")
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV_PATH)
    parser.add_argument("--out", type=Path, default=DEFAULT_MODEL_PATH)
    args = parser.parse_args()

    summary = train_and_evaluate(csv_path=args.csv, model_path=args.out)
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
