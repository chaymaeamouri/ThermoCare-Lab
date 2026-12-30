from django.conf import settings
from django.core.management.base import BaseCommand
from DHT.mqtt_subscriber import run_mqtt_subscriber


class Command(BaseCommand):
    help = "Lance le subscriber MQTT Django dans un processus distinct (Ctrl+C pour arrêter)."

    def handle(self, *args, **options):
        host = getattr(settings, "MQTT_BROKER_HOST", "127.0.0.1")
        port = getattr(settings, "MQTT_BROKER_PORT", 1883)
        topic = getattr(settings, "MQTT_TOPIC", "coldchain/measurements")
        qos = getattr(settings, "MQTT_QOS", 0)

        self.stdout.write(
            f"Subscriber MQTT démarré ({host}:{port}, topic={topic}, QoS={qos}). "
            "Appuyez sur Ctrl+C pour arrêter."
        )
        run_mqtt_subscriber()
        self.stdout.write("Subscriber MQTT arrêté proprement.")
