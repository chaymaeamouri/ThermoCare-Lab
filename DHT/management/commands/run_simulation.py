import time
from django.core.management.base import BaseCommand
from DHT.models import Reglages
from DHT.services import generate_simulated_measurement


class Command(BaseCommand):
    help = "Exécute le simulateur Cold Chain (1 relevé toutes les 20 s = 20 min par défaut)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--once",
            action="store_true",
            help="Génère un seul relevé simulé puis quitte.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Exécute même si simulation_enabled=False dans Réglages.",
        )
        parser.add_argument(
            "--scenario",
            default="auto",
            choices=["auto", "normal", "high", "low"],
            help="Scénario de génération de température simulée.",
        )

    def handle(self, *args, **options):
        once = options["once"]
        force = options["force"]
        scenario = options["scenario"]

        if once:
            reglages = Reglages.get_solo()
            if not reglages.simulation_enabled and not force:
                self.stdout.write("Simulation désactivée dans Réglages (utilisez --force).")
                return
            m = generate_simulated_measurement(scenario=scenario)
            self.stdout.write(
                f"Relevé simulé #{m.pk}: {m.temperature} °C / {m.humidity} % @ {m.recorded_at.isoformat()}"
            )
            return

        self.stdout.write("Boucle de simulation démarrée (Ctrl+C pour arrêter).")
        try:
            while True:
                reglages = Reglages.get_solo()
                if reglages.simulation_enabled or force:
                    m = generate_simulated_measurement(scenario=scenario)
                    self.stdout.write(
                        f"Relevé simulé #{m.pk}: {m.temperature} °C / {m.humidity} % @ {m.recorded_at.isoformat()}"
                    )
                time.sleep(max(1, reglages.simulation_interval_seconds))
        except KeyboardInterrupt:
            self.stdout.write("Simulation arrêtée proprement.")
