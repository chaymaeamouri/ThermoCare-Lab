from django.conf import settings
from django.db import models
from django.utils import timezone


class RoleChoices(models.TextChoices):
    """Rôles hiérarchiques Cold Chain correspondant aux groupes Django."""

    TECHNICIAN = "TECHNICIAN", "Technicien"
    MANAGER = "MANAGER", "Manager"
    CEO = "CEO", "CEO"


class SourceChoices(models.TextChoices):
    """Origine d'un relevé ou d'un incident (capteur réel ou simulation)."""

    REAL = "reel", "Réel"
    SIMULATION = "simulation", "Simulation"


class Operateur(models.Model):
    """Profil opérateur reliant un utilisateur Django à son rôle et ses canaux d'alerte."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="operateur",
    )
    role = models.CharField(
        max_length=20,
        choices=RoleChoices.choices,
        default=RoleChoices.TECHNICIAN,
    )
    email = models.EmailField(blank=True, default="")
    telegram_chat_id = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Opérateur"
        verbose_name_plural = "Opérateurs"

    def __str__(self):
        return f"{self.user.username} ({self.get_role_display()})"


class Refrigerator(models.Model):
    """Enceinte réfrigérée surveillée avec ses seuils thermiques configurables."""

    code = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=100)
    location = models.CharField(max_length=150, blank=True, default="")
    min_temp = models.FloatField(default=2.0)
    max_temp = models.FloatField(default=8.0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(min_temp__lt=models.F("max_temp")),
                name="check_refrigerator_min_lt_max",
            ),
        ]

    def __str__(self):
        return f"{self.code} - {self.name}"


class Sensor(models.Model):
    """Capteur physique (ESP8266 + DHT11) rattaché à un réfrigérateur."""

    HIGH_SEVERITY_SECONDS = 5 * 3600
    HIGH_SEVERITY_COUNT = 16

    refrigerator = models.ForeignKey(
        Refrigerator,
        on_delete=models.PROTECT,
        related_name="sensors",
    )
    device_uid = models.CharField(max_length=64, unique=True)
    sensor_type = models.CharField(max_length=30, default="DHT11")
    is_active = models.BooleanField(default=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.device_uid} ({self.sensor_type})"


class Measurement(models.Model):
    """Mesure de température et d'humidité (évolution de l'ancien modèle Dht11)."""

    HIGH_SEVERITY_SECONDS = 5 * 3600
    HIGH_SEVERITY_COUNT = 16

    refrigerator = models.ForeignKey(
        Refrigerator,
        on_delete=models.PROTECT,
        related_name="measurements",
    )
    sensor = models.ForeignKey(
        Sensor,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="measurements",
    )
    temperature = models.FloatField()
    humidity = models.FloatField()
    source = models.CharField(
        max_length=20,
        choices=SourceChoices.choices,
        default=SourceChoices.REAL,
        db_index=True,
    )
    recorded_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["refrigerator", "-recorded_at"],
                name="idx_meas_fridge_recorded",
            ),
            models.Index(
                fields=["source", "refrigerator", "-recorded_at"],
                name="idx_meas_source_fridge_rec",
            ),
        ]

    @property
    def date(self):
        """Alias Python en lecture vers recorded_at (ne permet pas les filtres ORM sur 'date')."""
        return self.recorded_at

    def __str__(self):
        return f"{self.temperature} °C / {self.humidity} %"


# Alias temporaire pour conserver les imports existants avant mise à jour des vues/serializers.
Dht11 = Measurement


class Incident(models.Model):
    """Incident thermique ouvert lorsqu'une mesure sort de la plage autorisée."""

    class Status(models.TextChoices):
        OPEN = "OPEN", "Ouvert"
        CLOSED = "CLOSED", "Fermé"
        ARCHIVED = "ARCHIVED", "Archivé"

    class Severity(models.TextChoices):
        LOW_TEMP = "LOW_TEMP", "Température trop basse"
        HIGH_TEMP = "HIGH_TEMP", "Température trop élevée"

    HIGH_SEVERITY_SECONDS = 5 * 3600
    HIGH_SEVERITY_COUNT = 16

    refrigerator = models.ForeignKey(
        Refrigerator,
        on_delete=models.PROTECT,
        related_name="incidents",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.OPEN,
        db_index=True,
    )
    source = models.CharField(
        max_length=20,
        choices=SourceChoices.choices,
        default=SourceChoices.REAL,
        db_index=True,
    )
    severity = models.CharField(
        max_length=20,
        choices=Severity.choices,
        default=Severity.HIGH_TEMP,
    )
    escalation_level = models.PositiveSmallIntegerField(default=0)
    is_acknowledged = models.BooleanField(default=False)
    opened_at = models.DateTimeField(default=timezone.now)
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="closed_incidents",
    )
    archived_at = models.DateTimeField(null=True, blank=True)
    archived_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="archived_incidents",
    )
    duration_seconds = models.PositiveBigIntegerField(null=True, blank=True)
    trigger_temp = models.FloatField()
    min_temp_observed = models.FloatField()
    max_temp_observed = models.FloatField()
    out_of_range_count = models.PositiveIntegerField(default=1)
    is_demo_alert_incident = models.BooleanField(default=False)

    class Meta:
        indexes = [
            models.Index(
                fields=["refrigerator", "status"],
                name="idx_inc_fridge_status",
            ),
            models.Index(
                fields=["source", "status"],
                name="idx_inc_source_status",
            ),
            models.Index(
                fields=["-opened_at"],
                name="idx_inc_opened_at",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["refrigerator", "source"],
                condition=models.Q(status="OPEN"),
                name="unique_open_incident_per_fridge_source",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status="OPEN",
                        closed_at__isnull=True,
                        duration_seconds__isnull=True,
                        archived_at__isnull=True,
                    )
                    | models.Q(
                        status="CLOSED",
                        closed_at__isnull=False,
                        closed_at__gte=models.F("opened_at"),
                        duration_seconds__isnull=False,
                        archived_at__isnull=True,
                    )
                    | models.Q(
                        status="ARCHIVED",
                        closed_at__isnull=False,
                        closed_at__gte=models.F("opened_at"),
                        duration_seconds__isnull=False,
                        archived_at__isnull=False,
                        archived_at__gte=models.F("closed_at"),
                    )
                ),
                name="check_incident_lifecycle_consistency",
            ),
        ]

    @property
    def is_high_severity(self):
        """Indique une gravité élevée à partir de 5 h (ou >= 16 relevés de 20 min)."""
        if self.status == self.Status.OPEN:
            elapsed = max(0, int((timezone.now() - self.opened_at).total_seconds()))
            return (
                elapsed >= self.HIGH_SEVERITY_SECONDS
                or self.out_of_range_count >= self.HIGH_SEVERITY_COUNT
            )
        return (
            (self.duration_seconds or 0) >= self.HIGH_SEVERITY_SECONDS
            or self.out_of_range_count >= self.HIGH_SEVERITY_COUNT
        )

    def __str__(self):
        return f"Incident #{self.pk} ({self.refrigerator.code} - {self.status})"


class Acknowledgment(models.Model):
    """Prise en charge (ACK) horodatée d'un incident par un opérateur."""

    incident = models.ForeignKey(
        Incident,
        on_delete=models.PROTECT,
        related_name="acknowledgments",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="incident_acknowledgments",
    )
    role_at_ack = models.CharField(
        max_length=20,
        choices=RoleChoices.choices,
        default=RoleChoices.TECHNICIAN,
    )
    note = models.CharField(max_length=255, blank=True, default="")
    acknowledged_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["incident", "role_at_ack"],
                name="unique_ack_per_incident_role",
            ),
        ]

    def __str__(self):
        return f"ACK Incident #{self.incident_id} par {self.user}"


class Comment(models.Model):
    """Commentaire horodaté rédigé par un opérateur sur un incident."""

    incident = models.ForeignKey(
        Incident,
        on_delete=models.PROTECT,
        related_name="comments",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="incident_comments",
    )
    content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Commentaire #{self.pk} sur Incident #{self.incident_id}"


class Notification(models.Model):
    """Journal immuable des tentatives de notification (ALERT / RESOLUTION)."""

    class NotificationType(models.TextChoices):
        ALERT = "ALERT", "Alerte"
        RESOLUTION = "RESOLUTION", "Retour à la normale"

    class Channel(models.TextChoices):
        EMAIL = "EMAIL", "Email"
        TELEGRAM = "TELEGRAM", "Telegram"
        SIMULATION = "SIMULATION", "Simulation"
        MOBILE_PUSH = "MOBILE_PUSH", "Notification mobile"
        VOICE_CALL = "VOICE_CALL", "Appel téléphonique"

    class DeliveryStatus(models.TextChoices):
        PENDING = "PENDING", "En attente"
        SENT = "SENT", "Envoyée"
        FAILED = "FAILED", "Échouée"
        SIMULATED = "SIMULATED", "Simulé"

    incident = models.ForeignKey(
        Incident,
        on_delete=models.PROTECT,
        related_name="notifications",
    )
    measurement = models.ForeignKey(
        Measurement,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="notifications",
    )
    recipient_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="notifications",
    )
    notification_type = models.CharField(
        max_length=20,
        choices=NotificationType.choices,
        default=NotificationType.ALERT,
    )
    escalation_level = models.PositiveSmallIntegerField(default=1)
    recipient_role = models.CharField(
        max_length=20,
        choices=RoleChoices.choices,
    )
    channel = models.CharField(
        max_length=20,
        choices=Channel.choices,
    )
    recipient_address = models.CharField(max_length=150)
    message = models.TextField()
    delivery_status = models.CharField(
        max_length=20,
        choices=DeliveryStatus.choices,
        default=DeliveryStatus.PENDING,
    )
    error_detail = models.TextField(blank=True, default="")
    attempted_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["incident", "escalation_level", "attempted_at"],
                name="idx_notif_inc_lvl_att",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "incident",
                    "measurement",
                    "notification_type",
                    "escalation_level",
                    "channel",
                    "recipient_address",
                ],
                condition=models.Q(delivery_status="PENDING"),
                name="unique_pending_notification_per_event",
            ),
            models.UniqueConstraint(
                fields=[
                    "incident",
                    "measurement",
                    "notification_type",
                    "escalation_level",
                    "channel",
                    "recipient_address",
                ],
                condition=models.Q(delivery_status="SENT"),
                name="unique_sent_notification_per_event",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        delivery_status="PENDING",
                        completed_at__isnull=True,
                    )
                    | models.Q(
                        delivery_status__in=["SENT", "FAILED", "SIMULATED"],
                        completed_at__isnull=False,
                    )
                ),
                name="check_notification_completion_consistency",
            ),
        ]

    def __str__(self):
        return (
            f"{self.notification_type} {self.channel} N{self.escalation_level} "
            f"({self.delivery_status})"
        )


class Reglages(models.Model):
    """Paramètres globaux de surveillance thermique et de simulation."""

    min_temp = models.FloatField(default=2.0)
    max_temp = models.FloatField(default=8.0)
    period_seconds = models.PositiveIntegerField(default=1200)
    simulation_enabled = models.BooleanField(default=False)
    simulation_interval_seconds = models.PositiveIntegerField(default=20)
    alertes_reelles = models.BooleanField(default=True)
    demo_alerts_once = models.BooleanField(
        default=False,
        verbose_name="Envoyer les alertes de démonstration une fois",
    )
    last_simulation_step_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Réglages"
        verbose_name_plural = "Réglages"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(min_temp__lt=models.F("max_temp")),
                name="check_reglages_min_lt_max",
            ),
            models.CheckConstraint(
                condition=models.Q(period_seconds__gte=1),
                name="check_reglages_period_gte_1",
            ),
            models.CheckConstraint(
                condition=models.Q(simulation_interval_seconds__gte=1),
                name="check_reglages_sim_interval_gte_1",
            ),
        ]

    @classmethod
    def get_solo(cls):
        """Retourne l'instance unique de configuration (créée avec les valeurs par défaut si absente)."""
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        mode = "ON" if self.simulation_enabled else "OFF"
        return (
            f"Réglages ({self.min_temp}..{self.max_temp} °C, "
            f"période={self.period_seconds}s, simulation={mode})"
        )
