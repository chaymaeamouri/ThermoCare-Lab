# Data migration attaching historical measurements coherently to a refrigerator and sensor.

from django.db import migrations


def attach_default_refrigerator_and_sensor(apps, schema_editor):
    db_alias = schema_editor.connection.alias
    Refrigerator = apps.get_model("DHT", "Refrigerator")
    Sensor = apps.get_model("DHT", "Sensor")
    Measurement = apps.get_model("DHT", "Measurement")

    default_refrigerator, _ = Refrigerator.objects.using(db_alias).get_or_create(
        code="FRIGO-01",
        defaults={
            "name": "Réfrigérateur Principal",
            "location": "Laboratoire",
            "min_temp": 2.0,
            "max_temp": 8.0,
            "is_active": True,
        },
    )
    default_sensor, _ = Sensor.objects.using(db_alias).get_or_create(
        device_uid="esp8266-001",
        defaults={
            "refrigerator": default_refrigerator,
            "sensor_type": "DHT11",
            "is_active": True,
        },
    )

    if default_sensor.refrigerator_id != default_refrigerator.id:
        raise RuntimeError(
            f"Incohérence : le capteur par défaut '{default_sensor.device_uid}' "
            f"(refrigerator_id={default_sensor.refrigerator_id}) n'appartient pas au "
            f"réfrigérateur par défaut '{default_refrigerator.code}' "
            f"(id={default_refrigerator.id})."
        )

    measurements = Measurement.objects.using(db_alias).select_related("sensor").order_by("id")

    for measurement in measurements:
        if measurement.refrigerator_id is not None and measurement.sensor_id is not None:
            if measurement.refrigerator_id != measurement.sensor.refrigerator_id:
                raise RuntimeError(
                    f"Incohérence sur la mesure id={measurement.id} : "
                    f"refrigerator_id={measurement.refrigerator_id} différent de "
                    f"sensor.refrigerator_id={measurement.sensor.refrigerator_id}."
                )
            continue

        if measurement.refrigerator_id is None and measurement.sensor_id is None:
            Measurement.objects.using(db_alias).filter(pk=measurement.pk).update(
                refrigerator_id=default_refrigerator.id,
                sensor_id=default_sensor.id,
            )
            continue

        if measurement.refrigerator_id is None and measurement.sensor_id is not None:
            if measurement.sensor.refrigerator_id is None:
                raise RuntimeError(
                    f"Impossible de rattacher la mesure id={measurement.id} : "
                    f"le capteur id={measurement.sensor_id} n'a pas de réfrigérateur."
                )
            Measurement.objects.using(db_alias).filter(pk=measurement.pk).update(
                refrigerator_id=measurement.sensor.refrigerator_id,
            )
            continue

        if measurement.refrigerator_id is not None and measurement.sensor_id is None:
            if measurement.refrigerator_id == default_refrigerator.id:
                coherent_sensor_id = default_sensor.id
            else:
                coherent_sensor = (
                    Sensor.objects.using(db_alias)
                    .filter(refrigerator_id=measurement.refrigerator_id)
                    .order_by("id")
                    .first()
                )
                coherent_sensor_id = coherent_sensor.id if coherent_sensor else None

            if coherent_sensor_id is not None:
                Measurement.objects.using(db_alias).filter(pk=measurement.pk).update(
                    sensor_id=coherent_sensor_id,
                )

    # Vérification finale stricte avant passage à la migration 0004 (refrigerator NOT NULL).
    for measurement in Measurement.objects.using(db_alias).select_related("sensor").all():
        if measurement.refrigerator_id is None:
            raise RuntimeError(
                f"Validation échouée : la mesure id={measurement.id} a encore refrigerator_id=NULL."
            )
        if (
            measurement.sensor_id is not None
            and measurement.refrigerator_id != measurement.sensor.refrigerator_id
        ):
            raise RuntimeError(
                f"Validation échouée sur la mesure id={measurement.id} : "
                f"refrigerator_id={measurement.refrigerator_id} != "
                f"sensor.refrigerator_id={measurement.sensor.refrigerator_id}."
            )


class Migration(migrations.Migration):

    dependencies = [
        ("DHT", "0002_refrigerator_sensor_rename_dht11_to_measurement"),
    ]

    operations = [
        migrations.RunPython(
            attach_default_refrigerator_and_sensor,
            migrations.RunPython.noop,
        ),
    ]
