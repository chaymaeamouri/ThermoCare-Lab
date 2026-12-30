# Generated for Incident, Acknowledgment, Comment, Notification and non-null Measurement.refrigerator.

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("DHT", "0003_migrate_existing_measurements"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterField(
            model_name="measurement",
            name="refrigerator",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="measurements",
                to="DHT.refrigerator",
            ),
        ),
        migrations.AddIndex(
            model_name="measurement",
            index=models.Index(
                fields=["refrigerator", "-recorded_at"],
                name="idx_meas_fridge_recorded",
            ),
        ),
        migrations.CreateModel(
            name="Incident",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "status",
                    models.CharField(
                        choices=[("OPEN", "Ouvert"), ("CLOSED", "Fermé"), ("ARCHIVED", "Archivé")],
                        db_index=True,
                        default="OPEN",
                        max_length=20,
                    ),
                ),
                (
                    "severity",
                    models.CharField(
                        choices=[("LOW_TEMP", "Température trop basse"), ("HIGH_TEMP", "Température trop élevée")],
                        default="HIGH_TEMP",
                        max_length=20,
                    ),
                ),
                ("escalation_level", models.PositiveSmallIntegerField(default=0)),
                ("is_acknowledged", models.BooleanField(default=False)),
                ("opened_at", models.DateTimeField(auto_now_add=True)),
                ("closed_at", models.DateTimeField(blank=True, null=True)),
                ("archived_at", models.DateTimeField(blank=True, null=True)),
                ("duration_seconds", models.PositiveBigIntegerField(blank=True, null=True)),
                ("trigger_temp", models.FloatField()),
                ("min_temp_observed", models.FloatField()),
                ("max_temp_observed", models.FloatField()),
                ("out_of_range_count", models.PositiveIntegerField(default=1)),
                (
                    "archived_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="archived_incidents",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "closed_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="closed_incidents",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "refrigerator",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="incidents",
                        to="DHT.refrigerator",
                    ),
                ),
            ],
        ),
        migrations.AddIndex(
            model_name="incident",
            index=models.Index(fields=["refrigerator", "status"], name="idx_inc_fridge_status"),
        ),
        migrations.AddIndex(
            model_name="incident",
            index=models.Index(fields=["-opened_at"], name="idx_inc_opened_at"),
        ),
        migrations.AddConstraint(
            model_name="incident",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status", "OPEN")),
                fields=("refrigerator",),
                name="unique_open_incident_per_refrigerator",
            ),
        ),
        migrations.AddConstraint(
            model_name="incident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("archived_at__isnull", True),
                        ("closed_at__isnull", True),
                        ("duration_seconds__isnull", True),
                        ("status", "OPEN"),
                    ),
                    models.Q(
                        ("archived_at__isnull", True),
                        ("closed_at__gte", models.F("opened_at")),
                        ("closed_at__isnull", False),
                        ("duration_seconds__isnull", False),
                        ("status", "CLOSED"),
                    ),
                    models.Q(
                        ("archived_at__gte", models.F("closed_at")),
                        ("archived_at__isnull", False),
                        ("closed_at__gte", models.F("opened_at")),
                        ("closed_at__isnull", False),
                        ("duration_seconds__isnull", False),
                        ("status", "ARCHIVED"),
                    ),
                    _connector="OR",
                ),
                name="check_incident_lifecycle_consistency",
            ),
        ),
        migrations.CreateModel(
            name="Acknowledgment",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "role_at_ack",
                    models.CharField(
                        choices=[("TECHNICIAN", "Technicien"), ("MANAGER", "Manager"), ("CEO", "CEO")],
                        default="TECHNICIAN",
                        max_length=20,
                    ),
                ),
                ("note", models.CharField(blank=True, default="", max_length=255)),
                ("acknowledged_at", models.DateTimeField(auto_now_add=True)),
                (
                    "incident",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="acknowledgments",
                        to="DHT.incident",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="incident_acknowledgments",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="Comment",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("content", models.TextField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "incident",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="comments",
                        to="DHT.incident",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="incident_comments",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="Notification",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "notification_type",
                    models.CharField(
                        choices=[("ALERT", "Alerte"), ("RESOLUTION", "Retour à la normale")],
                        default="ALERT",
                        max_length=20,
                    ),
                ),
                ("escalation_level", models.PositiveSmallIntegerField(default=1)),
                (
                    "recipient_role",
                    models.CharField(
                        choices=[("TECHNICIAN", "Technicien"), ("MANAGER", "Manager"), ("CEO", "CEO")],
                        max_length=20,
                    ),
                ),
                (
                    "channel",
                    models.CharField(
                        choices=[
                            ("EMAIL", "Email"),
                            ("TELEGRAM", "Telegram"),
                            ("MOBILE_PUSH", "Notification mobile"),
                            ("VOICE_CALL", "Appel téléphonique"),
                        ],
                        max_length=20,
                    ),
                ),
                ("recipient_address", models.CharField(max_length=150)),
                ("message", models.TextField()),
                (
                    "delivery_status",
                    models.CharField(
                        choices=[("PENDING", "En attente"), ("SENT", "Envoyée"), ("FAILED", "Échouée")],
                        default="PENDING",
                        max_length=20,
                    ),
                ),
                ("error_detail", models.TextField(blank=True, default="")),
                ("attempted_at", models.DateTimeField(auto_now_add=True)),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                (
                    "incident",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="notifications",
                        to="DHT.incident",
                    ),
                ),
                (
                    "recipient_user",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="notifications",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
        migrations.AddIndex(
            model_name="notification",
            index=models.Index(fields=["incident", "escalation_level", "attempted_at"], name="idx_notif_inc_lvl_att"),
        ),
        migrations.AddConstraint(
            model_name="notification",
            constraint=models.UniqueConstraint(
                condition=models.Q(("delivery_status", "PENDING")),
                fields=("incident", "notification_type", "escalation_level", "channel", "recipient_address"),
                name="unique_pending_notification_per_event",
            ),
        ),
        migrations.AddConstraint(
            model_name="notification",
            constraint=models.UniqueConstraint(
                condition=models.Q(("delivery_status", "SENT")),
                fields=("incident", "notification_type", "escalation_level", "channel", "recipient_address"),
                name="unique_sent_notification_per_event",
            ),
        ),
        migrations.AddConstraint(
            model_name="notification",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("completed_at__isnull", True), ("delivery_status", "PENDING")),
                    models.Q(("completed_at__isnull", False), ("delivery_status__in", ["SENT", "FAILED"])),
                    _connector="OR",
                ),
                name="check_notification_completion_consistency",
            ),
        ),
    ]
