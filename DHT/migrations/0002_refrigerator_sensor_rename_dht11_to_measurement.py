# Generated manually to preserve existing Dht11 measurements via RenameModel/RenameField.

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("DHT", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="Refrigerator",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("code", models.CharField(max_length=50, unique=True)),
                ("name", models.CharField(max_length=100)),
                ("location", models.CharField(blank=True, default="", max_length=150)),
                ("min_temp", models.FloatField(default=2.0)),
                ("max_temp", models.FloatField(default=8.0)),
                ("is_active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
        ),
        migrations.AddConstraint(
            model_name="refrigerator",
            constraint=models.CheckConstraint(
                condition=models.Q(("min_temp__lt", models.F("max_temp"))),
                name="check_refrigerator_min_lt_max",
            ),
        ),
        migrations.CreateModel(
            name="Sensor",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("device_uid", models.CharField(max_length=64, unique=True)),
                ("sensor_type", models.CharField(default="DHT11", max_length=30)),
                ("is_active", models.BooleanField(default=True)),
                ("last_seen_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "refrigerator",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="sensors",
                        to="DHT.refrigerator",
                    ),
                ),
            ],
        ),
        migrations.RenameModel(
            old_name="Dht11",
            new_name="Measurement",
        ),
        migrations.RenameField(
            model_name="measurement",
            old_name="date",
            new_name="recorded_at",
        ),
        migrations.AlterField(
            model_name="measurement",
            name="recorded_at",
            field=models.DateTimeField(auto_now_add=True, db_index=True),
        ),
        migrations.AddField(
            model_name="measurement",
            name="refrigerator",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="measurements",
                to="DHT.refrigerator",
            ),
        ),
        migrations.AddField(
            model_name="measurement",
            name="sensor",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="measurements",
                to="DHT.sensor",
            ),
        ),
    ]
