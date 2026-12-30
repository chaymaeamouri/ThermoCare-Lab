from datetime import timedelta
import json
import logging
import math
from django.db import IntegrityError, transaction
from django.db.models import F, Value
from django.db.models.functions import Greatest, Least
from django.utils import timezone
from .models import Incident, Measurement, Refrigerator, Reglages, Sensor, SourceChoices
from .notifications import process_incident_escalations, send_resolution_notifications

logger = logging.getLogger(__name__)
DEFAULT_DEVICE_UID = "esp8266-001"


class SensorNotFoundError(Exception):
    """Levée lorsque l'identifiant capteur (device_uid) est introuvable."""


class InactiveEntityError(Exception):
    """Levée lorsqu'une donnée ou entité (capteur/réfrigérateur) est invalide ou inactive."""

    def __init__(self, field, message):
        super().__init__(message)
        self.field = field
        self.message = message


class MqttPayloadError(InactiveEntityError):
    """Levée lorsqu'un payload JSON MQTT est malformé ou invalide."""


def _update_open_incident(refrigerator, temperature, severity):
    """Met à jour atomiquement l'incident OPEN réel d'un réfrigérateur."""
    return _update_open_incident_by_source(
        refrigerator, temperature, severity, SourceChoices.REAL
    )


def _update_open_incident_by_source(refrigerator, temperature, severity, source):
    """Met à jour atomiquement l'incident OPEN d'un réfrigérateur et d'une source."""
    return Incident.objects.filter(
        refrigerator=refrigerator,
        source=source,
        status=Incident.Status.OPEN,
    ).update(
        severity=severity,
        min_temp_observed=Least(F("min_temp_observed"), Value(temperature)),
        max_temp_observed=Greatest(F("max_temp_observed"), Value(temperature)),
        out_of_range_count=F("out_of_range_count") + 1,
    )


def process_measurement_incident_with_status(measurement, *, event_time=None, source=None):
    """Gère l'incident lié à une mesure et indique si une fermeture effective a eu lieu."""
    refrigerator = measurement.refrigerator
    temperature = measurement.temperature
    resolved_source = source or measurement.source or SourceChoices.REAL
    resolved_time = event_time or measurement.recorded_at or timezone.now()

    if temperature < refrigerator.min_temp:
        severity = Incident.Severity.LOW_TEMP
    elif temperature > refrigerator.max_temp:
        severity = Incident.Severity.HIGH_TEMP
    else:
        severity = None

    if severity is None:
        open_incident = Incident.objects.filter(
            refrigerator=refrigerator,
            source=resolved_source,
            status=Incident.Status.OPEN,
        ).first()
        if open_incident is None:
            return None, False

        closed_at = resolved_time
        if closed_at < open_incident.opened_at:
            closed_at = open_incident.opened_at
        duration_seconds = max(
            0, int((closed_at - open_incident.opened_at).total_seconds())
        )

        updated = Incident.objects.filter(
            pk=open_incident.pk,
            status=Incident.Status.OPEN,
        ).update(
            status=Incident.Status.CLOSED,
            closed_at=closed_at,
            duration_seconds=duration_seconds,
        )
        closed_incident = Incident.objects.get(pk=open_incident.pk)
        if updated == 1 and closed_incident.is_demo_alert_incident:
            Reglages.objects.filter(pk=1, demo_alerts_once=True).update(
                demo_alerts_once=False
            )
        return closed_incident, updated == 1

    if resolved_source == SourceChoices.REAL:
        updated = _update_open_incident(refrigerator, temperature, severity)
    else:
        updated = _update_open_incident_by_source(
            refrigerator, temperature, severity, resolved_source
        )
    if updated > 0:
        return (
            Incident.objects.filter(
                refrigerator=refrigerator,
                source=resolved_source,
                status=Incident.Status.OPEN,
            ).first(),
            False,
        )

    try:
        with transaction.atomic():
            return (
                Incident.objects.create(
                    refrigerator=refrigerator,
                    source=resolved_source,
                    status=Incident.Status.OPEN,
                    severity=severity,
                    opened_at=resolved_time,
                    trigger_temp=temperature,
                    min_temp_observed=temperature,
                    max_temp_observed=temperature,
                    out_of_range_count=1,
                ),
                False,
            )
    except IntegrityError:
        if resolved_source == SourceChoices.REAL:
            _update_open_incident(refrigerator, temperature, severity)
        else:
            _update_open_incident_by_source(
                refrigerator, temperature, severity, resolved_source
            )
        return (
            Incident.objects.filter(
                refrigerator=refrigerator,
                source=resolved_source,
                status=Incident.Status.OPEN,
            ).first(),
            False,
        )


def process_measurement_incident(measurement):
    """Crée, met à jour ou ferme l'incident d'un réfrigérateur selon la mesure."""
    incident, _ = process_measurement_incident_with_status(measurement)
    return incident


def _parse_finite_float(value, field_name, *, allow_string=True):
    if value is None or isinstance(value, bool):
        raise InactiveEntityError(field_name, f"La valeur '{field_name}' doit être un nombre fini.")
    if not allow_string and not isinstance(value, (int, float)):
        raise MqttPayloadError(field_name, f"La valeur '{field_name}' doit être numérique.")
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        raise InactiveEntityError(field_name, f"La valeur '{field_name}' doit être un nombre fini.") from exc
    if not math.isfinite(numeric):
        raise InactiveEntityError(field_name, f"La valeur '{field_name}' doit être un nombre fini.")
    return numeric


def _normalize_device_uid(device_uid, *, allow_default=True):
    if device_uid is None:
        if not allow_default:
            raise InactiveEntityError("device_uid", "Le champ 'device_uid' est obligatoire.")
        return DEFAULT_DEVICE_UID
    if isinstance(device_uid, str):
        resolved_uid = device_uid.strip()
        if not resolved_uid:
            raise InactiveEntityError("device_uid", "Le champ 'device_uid' ne peut pas être vide.")
        return resolved_uid
    raise InactiveEntityError("device_uid", "Le champ 'device_uid' doit être une chaîne de caractères.")


def _reject_json_constant(constant):
    raise ValueError(f"Constante JSON non autorisée : {constant}")


def parse_mqtt_measurement_payload(raw_payload):
    """Valide strictement un message JSON MQTT avant ingestion."""
    if isinstance(raw_payload, (bytes, bytearray)):
        try:
            text = raw_payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MqttPayloadError("payload", "Le payload MQTT doit être encodé en UTF-8.") from exc
    elif isinstance(raw_payload, str):
        text = raw_payload
    else:
        raise MqttPayloadError("payload", "Le payload MQTT doit être une chaîne JSON ou des octets UTF-8.")

    try:
        data = json.loads(text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise MqttPayloadError("payload", f"Payload JSON MQTT invalide : {exc}") from exc

    if not isinstance(data, dict):
        raise MqttPayloadError("payload", "Le payload MQTT doit être un objet JSON.")

    for required_field in ("temperature", "humidity", "device_uid"):
        if required_field not in data:
            raise MqttPayloadError(
                required_field,
                f"Le champ obligatoire '{required_field}' est manquant.",
            )

    temperature = _parse_finite_float(data["temperature"], "temperature", allow_string=False)
    humidity = _parse_finite_float(data["humidity"], "humidity", allow_string=False)
    device_uid = _normalize_device_uid(data["device_uid"], allow_default=False)

    return {
        "temperature": temperature,
        "humidity": humidity,
        "device_uid": device_uid,
    }


def ingest_measurement(
    *,
    temperature,
    humidity,
    device_uid=None,
    allow_default_device=True,
    recorded_at=None,
    source=SourceChoices.REAL,
):
    """Valide, enregistre une mesure et déclenche incidents et notifications."""
    temp_val = _parse_finite_float(temperature, "temperature")
    hum_val = _parse_finite_float(humidity, "humidity")
    resolved_uid = _normalize_device_uid(device_uid, allow_default=allow_default_device)
    event_time = recorded_at or timezone.now()
    resolved_source = source or SourceChoices.REAL

    sensor = (
        Sensor.objects.select_related("refrigerator")
        .filter(device_uid=resolved_uid)
        .first()
    )
    if sensor is None:
        raise SensorNotFoundError(f"Capteur '{resolved_uid}' introuvable.")
    if not sensor.is_active:
        raise InactiveEntityError("device_uid", f"Le capteur '{resolved_uid}' est inactif.")
    if not sensor.refrigerator.is_active:
        raise InactiveEntityError(
            "refrigerator",
            f"Le réfrigérateur '{sensor.refrigerator.code}' est inactif.",
        )

    with transaction.atomic():
        instance = Measurement.objects.create(
            refrigerator=sensor.refrigerator,
            sensor=sensor,
            temperature=temp_val,
            humidity=hum_val,
            source=resolved_source,
            recorded_at=event_time,
        )
        if resolved_source == SourceChoices.REAL:
            Sensor.objects.filter(pk=sensor.pk).update(last_seen_at=instance.recorded_at)

    incident, closed_now = process_measurement_incident_with_status(
        instance,
        event_time=instance.recorded_at,
        source=resolved_source,
    )

    try:
        if closed_now and incident is not None:
            if resolved_source == SourceChoices.REAL:
                send_resolution_notifications(incident)
        elif incident is not None and incident.status == Incident.Status.OPEN:
            process_incident_escalations(
                incident,
                now=instance.recorded_at,
                measurement=instance,
            )
    except Exception:
        logger.exception(
            "Erreur inattendue lors du traitement des notifications de l'incident."
        )

    return instance


SIMULATION_TEMP_CYCLE = (
    4.8,
    5.4,
    7.5,
    8.4,
    9.2,
    10.1,
    10.8,
    11.2,
    10.7,
    10.3,
    9.4,
    8.6,
    7.1,
    6.2,
    5.1,
)
SIMULATION_HUMIDITY_CYCLE = (
    68.0,
    69.0,
    71.0,
    71.0,
    72.0,
    73.0,
    68.0,
    69.0,
    70.0,
    71.0,
    72.0,
    73.0,
    68.0,
    69.0,
    70.0,
)


def generate_simulated_measurement(
    *,
    refrigerator=None,
    scenario="auto",
    enforce_interval=False,
    return_status=False,
):
    """Génère un relevé simulé espacé de period_seconds (défaut 1200 s = 20 min)."""
    with transaction.atomic():
        reglages, _ = Reglages.objects.select_for_update().get_or_create(pk=1)
        target_fridge = refrigerator
        if target_fridge is None:
            target_fridge = (
                Refrigerator.objects.filter(is_active=True).order_by("id").first()
            )
        if target_fridge is None:
            raise InactiveEntityError(
                "refrigerator", "Aucun réfrigérateur actif pour la simulation."
            )
        if not target_fridge.is_active:
            raise InactiveEntityError(
                "refrigerator",
                f"Le réfrigérateur '{target_fridge.code}' est inactif.",
            )

        sensor = (
            Sensor.objects.filter(refrigerator=target_fridge, is_active=True)
            .order_by("id")
            .first()
        )
        if sensor is None:
            raise SensorNotFoundError(
                f"Aucun capteur actif rattaché au réfrigérateur '{target_fridge.code}'."
            )

        now = timezone.now()
        last_measurement = (
            Measurement.objects.filter(
                refrigerator=target_fridge,
                source=SourceChoices.SIMULATION,
            )
            .order_by("-recorded_at", "-id")
            .first()
        )

        if enforce_interval and reglages.last_simulation_step_at is not None:
            elapsed_wall = (now - reglages.last_simulation_step_at).total_seconds()
            if elapsed_wall < max(1, reglages.simulation_interval_seconds) - 1:
                if return_status:
                    return last_measurement, False
                return last_measurement

        if last_measurement is not None:
            next_recorded_at = last_measurement.recorded_at + timedelta(
                seconds=reglages.period_seconds
            )
        else:
            next_recorded_at = now

        count = Measurement.objects.filter(
            refrigerator=target_fridge,
            source=SourceChoices.SIMULATION,
        ).count()
        normalized_scenario = (scenario or "auto").strip().lower()
        if normalized_scenario == "normal":
            mid = (target_fridge.min_temp + target_fridge.max_temp) / 2.0
            temp = round(mid + ((count % 5) - 2) * 0.5, 1)
            hum = round(68.0 + (count % 4), 1)
        elif normalized_scenario == "high":
            temp = round(target_fridge.max_temp + 0.6 + (count % 4) * 0.6, 1)
            hum = round(70.0 + (count % 4), 1)
        elif normalized_scenario == "low":
            temp = round(target_fridge.min_temp - 0.5 - (count % 3) * 0.4, 1)
            hum = round(68.0 + (count % 3), 1)
        else:
            idx = count % len(SIMULATION_TEMP_CYCLE)
            temp = SIMULATION_TEMP_CYCLE[idx]
            hum = SIMULATION_HUMIDITY_CYCLE[idx]

        Reglages.objects.filter(pk=reglages.pk).update(last_simulation_step_at=now)

    instance = ingest_measurement(
        temperature=temp,
        humidity=hum,
        device_uid=sensor.device_uid,
        allow_default_device=False,
        recorded_at=next_recorded_at,
        source=SourceChoices.SIMULATION,
    )
    if return_status:
        return instance, True
    return instance
