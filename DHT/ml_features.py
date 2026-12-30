"""Extraction causale des 17 variables d'entrée pour la prédiction IA à 15 minutes."""

import pandas as pd

HORIZON_MINUTES = 15
WINDOW_MINUTES = 15
STEP_SECONDS = 60

ALLOWED_RAW_COLUMNS = ("Timestamp", "Temperature", "Humidity")
EXCLUDED_CSV_COLUMNS = ("Ambient_Temp", "Door_Status", "Compressor", "Power_Status")

FEATURE_NAMES = [
    "temperature_t",
    "humidity_t",
    "hour",
    "minute",
    "temp_lag_1",
    "temp_lag_5",
    "temp_lag_10",
    "temp_lag_15",
    "hum_lag_5",
    "hum_lag_15",
    "temp_diff_5",
    "temp_diff_15",
    "hum_diff_5",
    "temp_mean_15",
    "temp_std_15",
    "temp_min_15",
    "temp_max_15",
]

TARGET_COLUMN = "target_temp_15m"


def compute_causal_features(df):
    """Calcule les 17 features strictement causales (<= t) sur une grille de 1 minute."""
    work = df.loc[:, list(ALLOWED_RAW_COLUMNS)].copy()
    work["Timestamp"] = pd.to_datetime(work["Timestamp"])
    work = work.sort_values("Timestamp").reset_index(drop=True)

    temp = work["Temperature"].astype(float)
    hum = work["Humidity"].astype(float)

    features = pd.DataFrame(index=work.index)
    features["Timestamp"] = work["Timestamp"]
    features["temperature_t"] = temp
    features["humidity_t"] = hum
    features["hour"] = work["Timestamp"].dt.hour.astype(int)
    features["minute"] = work["Timestamp"].dt.minute.astype(int)

    features["temp_lag_1"] = temp.shift(1)
    features["temp_lag_5"] = temp.shift(5)
    features["temp_lag_10"] = temp.shift(10)
    features["temp_lag_15"] = temp.shift(15)

    features["hum_lag_5"] = hum.shift(5)
    features["hum_lag_15"] = hum.shift(15)

    features["temp_diff_5"] = temp - features["temp_lag_5"]
    features["temp_diff_15"] = temp - features["temp_lag_15"]
    features["hum_diff_5"] = hum - features["hum_lag_5"]

    rolling_temp = temp.rolling(window=WINDOW_MINUTES + 1, min_periods=WINDOW_MINUTES + 1, center=False)
    features["temp_mean_15"] = rolling_temp.mean()
    features["temp_std_15"] = rolling_temp.std(ddof=0)
    features["temp_min_15"] = rolling_temp.min()
    features["temp_max_15"] = rolling_temp.max()

    return features


def build_training_dataframe(raw_df):
    """Prépare le DataFrame d'entraînement avec les 17 features causales et la cible T(t+15)."""
    missing = [col for col in ALLOWED_RAW_COLUMNS if col not in raw_df.columns]
    if missing:
        raise ValueError(f"Colonnes manquantes dans le CSV : {missing}")

    work = raw_df.loc[:, list(ALLOWED_RAW_COLUMNS)].copy()
    work["Timestamp"] = pd.to_datetime(work["Timestamp"])
    if work["Timestamp"].duplicated().any():
        raise ValueError("Timestamps dupliqués détectés dans le dataset.")
    work = work.sort_values("Timestamp").reset_index(drop=True)

    deltas = work["Timestamp"].diff().dropna().dt.total_seconds().unique()
    if len(deltas) != 1 or float(deltas[0]) != float(STEP_SECONDS):
        raise ValueError(f"Pas temporel non constant à {STEP_SECONDS}s : {deltas}")

    features = compute_causal_features(work)
    features[TARGET_COLUMN] = work["Temperature"].astype(float).shift(-HORIZON_MINUTES)

    # Supprime les 15 premières lignes (fenêtre incomplète) et les 15 dernières (cible absente).
    dataset = features.dropna().reset_index(drop=True)
    return dataset
