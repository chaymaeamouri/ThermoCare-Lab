from django.core.management import call_command
from django.core.management.base import BaseCommand
from DHT.models import (
    Incident,
    Measurement,
    Notification,
    Refrigerator,
    Reglages,
    Sensor,
    SourceChoices,
)
from DHT.services import SIMULATION_TEMP_CYCLE, generate_simulated_measurement


class Command(BaseCommand):
    help = (
        "Prépare la démonstration ThermoCare Lab : comptes démo (.env), "
        "réglages par défaut et un cycle simulé complet (15 relevés)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--reset-sim",
            action="store_true",
            help="Supprime d'abord les données de simulation précédentes avant de rejouer le cycle.",
        )

    def handle(self, *args, **options):
        call_command("create_demo_accounts", stdout=self.stdout)

        fridge, _ = Refrigerator.objects.get_or_create(
            code="FRIGO-01",
            defaults={
                "name": "Réfrigérateur Principal",
                "location": "Laboratoire",
                "min_temp": 2.0,
                "max_temp": 8.0,
                "is_active": True,
            },
        )
        Sensor.objects.get_or_create(
            device_uid="esp8266-001",
            defaults={
                "refrigerator": fridge,
                "sensor_type": "DHT11",
                "is_active": True,
            },
        )

        reglages = Reglages.get_solo()
        reglages.min_temp = 2.0
        reglages.max_temp = 8.0
        reglages.period_seconds = 1200
        reglages.simulation_enabled = False
        reglages.simulation_interval_seconds = 20
        reglages.save()

        if options["reset_sim"]:
            sim_incidents = Incident.objects.filter(source=SourceChoices.SIMULATION)
            Notification.objects.filter(incident__in=sim_incidents).delete()
            sim_incidents.delete()
            Measurement.objects.filter(source=SourceChoices.SIMULATION).delete()

        created_count = 0
        for _ in SIMULATION_TEMP_CYCLE:
            generate_simulated_measurement(
                refrigerator=fridge,
                scenario="auto",
                enforce_interval=False,
            )
            created_count += 1

        self.stdout.write(
            f"Démo prête : {created_count} relevés simulés générés sur {fridge.code}."
        )
