from pathlib import Path
from django.core.management.base import BaseCommand
from DHT.ml_train_c1 import DEFAULT_CSV_PATH, DEFAULT_MODEL_PATH, train_and_evaluate_c1


class Command(BaseCommand):
    help = "Entraîne le modèle RandomForestRegressor (+15 min) avec découpage chronologique et affiche MAE/RMSE."

    def add_arguments(self, parser):
        parser.add_argument(
            "--csv",
            type=Path,
            default=DEFAULT_CSV_PATH,
            help="Chemin du fichier CSV d'entraînement (colonnes Timestamp, Temperature, Humidity).",
        )
        parser.add_argument(
            "--out",
            type=Path,
            default=DEFAULT_MODEL_PATH,
            help="Chemin de sauvegarde de l'artefact joblib.",
        )

    def handle(self, *args, **options):
        summary = train_and_evaluate_c1(csv_path=options["csv"], model_path=options["out"])
        test_metrics = summary["metrics"]["test"]
        val_metrics = summary["metrics"]["validation"]
        self.stdout.write(
            f"Modèle sauvegardé : {summary['model_path']} ({summary['model_size_bytes']} octets)"
        )
        self.stdout.write(
            f"Validation macro — MAE={val_metrics['macro_average']['mae']} °C, "
            f"RMSE={val_metrics['macro_average']['rmse']} °C"
        )
        self.stdout.write(
            f"Test macro — MAE={test_metrics['macro_average']['mae']} °C, "
            f"RMSE={test_metrics['macro_average']['rmse']} °C"
        )
        for freq, vals in test_metrics["by_frequency"].items():
            self.stdout.write(
                f"  [{freq}] MAE={vals['mae']} °C, RMSE={vals['rmse']} °C, R²={vals['r2']}"
            )
