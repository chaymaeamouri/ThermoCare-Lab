"""Subscriber MQTT (processus distinct) pour l'ingestion des mesures Cold Chain."""

import logging
from django.conf import settings
from django.db import close_old_connections
import paho.mqtt.client as mqtt
from .services import (
    InactiveEntityError,
    MqttPayloadError,
    SensorNotFoundError,
    ingest_measurement,
    parse_mqtt_measurement_payload,
)

logger = logging.getLogger(__name__)


def _is_reason_code_ok(reason_code):
    is_failure = getattr(reason_code, "is_failure", None)
    if is_failure is not None:
        return not bool(is_failure)
    return reason_code == 0


def process_mqtt_message(raw_payload, *, topic=""):
    """Valide un message MQTT et l'ingère sans jamais interrompre le subscriber."""
    close_old_connections()
    try:
        parsed = parse_mqtt_measurement_payload(raw_payload)
        measurement = ingest_measurement(
            temperature=parsed["temperature"],
            humidity=parsed["humidity"],
            device_uid=parsed["device_uid"],
            allow_default_device=False,
        )
        logger.info(
            "Mesure MQTT enregistrée (id=%s, capteur=%s, topic=%s).",
            measurement.pk,
            parsed["device_uid"],
            topic or getattr(settings, "MQTT_TOPIC", "coldchain/measurements"),
        )
        return measurement
    except (MqttPayloadError, InactiveEntityError, SensorNotFoundError) as exc:
        logger.warning(
            "Message MQTT ignoré (topic=%s) : %s",
            topic or getattr(settings, "MQTT_TOPIC", "coldchain/measurements"),
            exc,
        )
        return None
    except Exception:
        logger.exception(
            "Erreur inattendue lors du traitement d'un message MQTT (topic=%s).",
            topic or getattr(settings, "MQTT_TOPIC", "coldchain/measurements"),
        )
        return None
    finally:
        close_old_connections()


def build_mqtt_client(*, topic=None, qos=None, client_id=None):
    """Construit un client Paho MQTT v2 configuré pour le topic unique Cold Chain."""
    target_topic = topic or getattr(settings, "MQTT_TOPIC", "coldchain/measurements")
    target_qos = int(getattr(settings, "MQTT_QOS", 0) if qos is None else qos)
    resolved_client_id = client_id or getattr(
        settings, "MQTT_CLIENT_ID", "coldchain-django-subscriber"
    )

    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id=resolved_client_id,
        reconnect_on_failure=True,
    )

    def on_connect(mqtt_client, userdata, connect_flags, reason_code, properties):
        if _is_reason_code_ok(reason_code):
            mqtt_client.subscribe(target_topic, qos=target_qos)
            logger.info(
                "Connecté au broker MQTT ; abonné au topic '%s' (QoS=%s).",
                target_topic,
                target_qos,
            )
        else:
            logger.warning(
                "Connexion broker MQTT refusée (reason_code=%s).",
                reason_code,
            )

    def on_disconnect(mqtt_client, userdata, disconnect_flags, reason_code, properties):
        if _is_reason_code_ok(reason_code):
            logger.info("Déconnexion propre du broker MQTT.")
        else:
            logger.warning(
                "Déconnexion inattendue du broker MQTT (reason_code=%s) ; reconnexion gérée par la boucle.",
                reason_code,
            )

    def on_message(mqtt_client, userdata, message):
        msg_topic = getattr(message, "topic", "") or target_topic
        process_mqtt_message(getattr(message, "payload", b""), topic=msg_topic)

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    return client


def run_mqtt_subscriber(
    *,
    host=None,
    port=None,
    topic=None,
    qos=None,
    keepalive=None,
    client_id=None,
):
    """Démarre la boucle unique du subscriber MQTT jusqu'à interruption Ctrl+C."""
    broker_host = host or getattr(settings, "MQTT_BROKER_HOST", "127.0.0.1")
    broker_port = int(getattr(settings, "MQTT_BROKER_PORT", 1883) if port is None else port)
    broker_keepalive = int(
        getattr(settings, "MQTT_KEEPALIVE", 60) if keepalive is None else keepalive
    )
    target_topic = topic or getattr(settings, "MQTT_TOPIC", "coldchain/measurements")
    target_qos = int(getattr(settings, "MQTT_QOS", 0) if qos is None else qos)

    client = build_mqtt_client(
        topic=target_topic,
        qos=target_qos,
        client_id=client_id,
    )

    logger.info(
        "Démarrage du subscriber MQTT vers %s:%s (topic=%s, QoS=%s).",
        broker_host,
        broker_port,
        target_topic,
        target_qos,
    )

    try:
        client.connect(broker_host, broker_port, keepalive=broker_keepalive)
        client.loop_forever()
    except KeyboardInterrupt:
        logger.info("Arrêt demandé par l'utilisateur (Ctrl+C).")
    finally:
        try:
            client.disconnect()
        except Exception:
            logger.debug("Erreur ignorée lors de la fermeture du client MQTT.", exc_info=True)
        close_old_connections()
