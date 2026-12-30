"""Extraction causale des 9 variables C1 multi-fréquences pour la prédiction à +15 minutes."""

import pandas as pd

HORIZON_MINUTES = 15
FREQUENCIES_MINUTES = (1, 5, 10, 20)
DEFAULT_FREQUENCY_MINUTES = 20
STEP_SECONDS = 60

ALLOWED_RAW_COLUMNS = ("Timestamp", "Temperature", "Humidity")
EXCLUDED_CSV_COLUMNS = ("Ambient_Temp", "Door_Status", "Compressor", "Power_Status")

FEATURE_NAMES = [
    "temperature_t",
    "humidity_t",
    "hour",
    "minute",
    "dt_minutes",
    "temp_delta",
    "hum_delta",
    "temp_rate_per_min",
    "hum_rate_per_min",
]

TARGET_COLUMN = "target_temp_15m"


def compute_c1_features_from_pair(prev_ts, prev_temp, prev_hum, curr_ts, curr_temp, curr_hum):
    """Calcule le vecteur ordonné des 9 variables C1 à partir de deux mesures réelles consécutives."""
    prev_dt = pd.Timestamp(prev_ts)
    curr_dt = pd.Timestamp(curr_ts)
    dt_minutes = (curr_dt - prev_dt).total_seconds() / 60.0
    if dt_minutes <= 0:
        raise ValueError(f"dt_minutes doit être strictement positif, reçu {dt_minutes}.")

    temp_t = float(curr_temp)
    hum_t = float(curr_hum)
    temp_delta = temp_t - float(prev_temp)
    hum_delta = hum_t - float(prev_hum)

    return [
        temp_t,
        hum_t,
        int(curr_dt.hour),
        int(curr_dt.minute),
        float(dt_minutes),
        float(temp_delta),
        float(hum_delta),
        float(temp_delta / dt_minutes),
        float(hum_delta / dt_minutes),
    ]


def validate_raw_dataframe(raw_df):
    """Valide les colonnes autorisées, l'unicité des horodatages et le pas constant de 60 s."""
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

    work["Temperature"] = work["Temperature"].astype(float)
    work["Humidity"] = work["Humidity"].astype(float)
    return work


def build_frequency_samples(validated_df, freq_minutes, horizon_minutes=HORIZON_MINUTES):
    """Sélectionne les lignes réelles toutes les `freq_minutes` minutes sans interpolation."""
    if freq_minutes <= 0:
        raise ValueError("freq_minutes doit être strictement positif.")

    raw_temp_by_ts = validated_df.set_index("Timestamp")["Temperature"]
    sampled = validated_df.iloc[::freq_minutes].copy().reset_index(drop=True)

    prev_ts = sampled["Timestamp"].shift(1)
    prev_temp = sampled["Temperature"].shift(1)
    prev_hum = sampled["Humidity"].shift(1)

    dt_minutes = (sampled["Timestamp"] - prev_ts).dt.total_seconds() / 60.0
    temp_delta = sampled["Temperature"] - prev_temp
    hum_delta = sampled["Humidity"] - prev_hum

    target_ts = sampled["Timestamp"] + pd.Timedelta(minutes=horizon_minutes)
    target_temp = target_ts.map(raw_temp_by_ts)

    frame = pd.DataFrame(
        {
            "Timestamp": sampled["Timestamp"],
            "prev_ts": prev_ts,
            "target_ts": target_ts,
            "freq_minutes": int(freq_minutes),
            "temperature_t": sampled["Temperature"],
            "humidity_t": sampled["Humidity"],
            "hour": sampled["Timestamp"].dt.hour.astype(int),
            "minute": sampled["Timestamp"].dt.minute.astype(int),
            "dt_minutes": dt_minutes,
            "temp_delta": temp_delta,
            "hum_delta": hum_delta,
            "temp_rate_per_min": temp_delta / dt_minutes,
            "hum_rate_per_min": hum_delta / dt_minutes,
            TARGET_COLUMN: target_temp,
        }
    )

    frame = frame.dropna().reset_index(drop=True)
    if (frame["dt_minutes"] <= 0).any():
        raise AssertionError("Intervalle dt_minutes <= 0 détecté.")
    return frame


def build_c1_training_dataframe(
    raw_df,
    frequencies=FREQUENCIES_MINUTES,
    horizon_minutes=HORIZON_MINUTES,
):
    """Construit le dataset multi-fréquences C1 à partir des seules observations réelles du CSV."""
    work = validate_raw_dataframe(raw_df)
    parts = [build_frequency_samples(work, freq_minutes=f, horizon_minutes=horizon_minutes) for f in frequencies]
    combined = pd.concat(parts, ignore_index=True)
    combined = combined.sort_values(["Timestamp", "freq_minutes"]).reset_index(drop=True)
    return combined
