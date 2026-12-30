from django.utils import timezone
from rest_framework import serializers
from .models import (
    Acknowledgment,
    Comment,
    Incident,
    Measurement,
    Notification,
    Refrigerator,
    Reglages,
    RoleChoices,
)
from .notifications import resolve_user_role


class DHT11serialize(serializers.ModelSerializer):
    """Serializer historique conservé pour GET /list/ et POST /post/."""

    date = serializers.DateTimeField(source="recorded_at", read_only=True)
    device_uid = serializers.CharField(
        write_only=True,
        required=False,
        allow_blank=False,
    )

    class Meta:
        model = Measurement
        fields = ["id", "temperature", "humidity", "date", "device_uid"]
        read_only_fields = ["id", "date"]


class RefrigeratorSummarySerializer(serializers.ModelSerializer):
    class Meta:
        model = Refrigerator
        fields = ["id", "code", "name", "location", "min_temp", "max_temp", "is_active"]


class MeasurementHistorySerializer(serializers.ModelSerializer):
    refrigerator_code = serializers.CharField(source="refrigerator.code", read_only=True)
    sensor_uid = serializers.SerializerMethodField()
    in_range = serializers.SerializerMethodField()

    class Meta:
        model = Measurement
        fields = [
            "id",
            "refrigerator_code",
            "sensor_uid",
            "temperature",
            "humidity",
            "source",
            "in_range",
            "recorded_at",
        ]

    def get_sensor_uid(self, obj):
        return obj.sensor.device_uid if obj.sensor else None

    def get_in_range(self, obj):
        return obj.refrigerator.min_temp <= obj.temperature <= obj.refrigerator.max_temp


class AcknowledgmentSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source="user.username", read_only=True)

    class Meta:
        model = Acknowledgment
        fields = ["id", "incident_id", "username", "role_at_ack", "note", "acknowledged_at"]


class CommentCreateSerializer(serializers.Serializer):
    content = serializers.CharField(required=True, allow_blank=False, trim_whitespace=True)


class CommentSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source="user.username", read_only=True)
    role = serializers.SerializerMethodField()

    class Meta:
        model = Comment
        fields = ["id", "incident_id", "username", "role", "content", "created_at"]

    def get_role(self, obj):
        return resolve_user_role(obj.user)


class NotificationLogSerializer(serializers.ModelSerializer):
    recipient_username = serializers.CharField(
        source="recipient_user.username", read_only=True, default=None
    )

    class Meta:
        model = Notification
        fields = [
            "id",
            "measurement_id",
            "notification_type",
            "escalation_level",
            "recipient_role",
            "channel",
            "recipient_address",
            "recipient_username",
            "delivery_status",
            "attempted_at",
            "completed_at",
            "error_detail",
        ]


class OpenIncidentSummarySerializer(serializers.ModelSerializer):
    duration_seconds = serializers.SerializerMethodField()
    is_high_severity = serializers.BooleanField(read_only=True)
    severity_level_label = serializers.SerializerMethodField()
    acknowledgments = AcknowledgmentSerializer(many=True, read_only=True)
    acks_summary = serializers.SerializerMethodField()
    acks_count = serializers.SerializerMethodField()
    comments = CommentSerializer(many=True, read_only=True)
    notifications = NotificationLogSerializer(many=True, read_only=True)

    class Meta:
        model = Incident
        fields = [
            "id",
            "source",
            "status",
            "severity",
            "is_high_severity",
            "severity_level_label",
            "escalation_level",
            "is_acknowledged",
            "opened_at",
            "duration_seconds",
            "trigger_temp",
            "min_temp_observed",
            "max_temp_observed",
            "out_of_range_count",
            "acknowledgments",
            "acks_summary",
            "acks_count",
            "comments",
            "notifications",
        ]

    def get_duration_seconds(self, obj):
        if obj.status != Incident.Status.OPEN:
            return obj.duration_seconds
        now = timezone.now()
        return max(0, int((now - obj.opened_at).total_seconds()))

    def get_severity_level_label(self, obj):
        return "Gravité élevée (≥ 5 h)" if obj.is_high_severity else "Moins de 5 h"

    def get_acks_summary(self, obj):
        by_role = {}
        for ack in obj.acknowledgments.all():
            if ack.role_at_ack not in by_role:
                by_role[ack.role_at_ack] = ack
        summary = []
        for role_value, role_label in (
            (RoleChoices.TECHNICIAN, "Technicien"),
            (RoleChoices.MANAGER, "Manager"),
            (RoleChoices.CEO, "CEO"),
        ):
            ack = by_role.get(role_value)
            summary.append(
                {
                    "role": role_value,
                    "role_label": role_label,
                    "acknowledged": ack is not None,
                    "username": ack.user.username if ack is not None else None,
                    "acknowledged_at": ack.acknowledged_at.isoformat() if ack is not None else None,
                    "note": ack.note if ack is not None else "",
                }
            )
        return summary

    def get_acks_count(self, obj):
        return len({ack.role_at_ack for ack in obj.acknowledgments.all()})


class IncidentDetailSerializer(OpenIncidentSummarySerializer):
    refrigerator_code = serializers.CharField(source="refrigerator.code", read_only=True)
    archived_by_username = serializers.CharField(
        source="archived_by.username", read_only=True, default=None
    )

    class Meta(OpenIncidentSummarySerializer.Meta):
        fields = [
            "id",
            "refrigerator_code",
            *OpenIncidentSummarySerializer.Meta.fields,
            "closed_at",
            "archived_at",
            "archived_by_username",
        ]


class LoginSerializer(serializers.Serializer):
    username = serializers.CharField(required=True, allow_blank=False)
    password = serializers.CharField(required=True, allow_blank=False, write_only=True)


class AcknowledgmentCreateSerializer(serializers.Serializer):
    note = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
        default="",
    )


class ArchivedIncidentSerializer(serializers.ModelSerializer):
    archived_by_username = serializers.CharField(
        source="archived_by.username", read_only=True
    )

    class Meta:
        model = Incident
        fields = [
            "id",
            "status",
            "opened_at",
            "closed_at",
            "duration_seconds",
            "archived_at",
            "archived_by_username",
        ]


class ReglagesSerializer(serializers.ModelSerializer):
    class Meta:
        model = Reglages
        fields = [
            "id",
            "min_temp",
            "max_temp",
            "period_seconds",
            "simulation_enabled",
            "simulation_interval_seconds",
            "alertes_reelles",
            "demo_alerts_once",
            "updated_at",
        ]
        read_only_fields = ["id", "updated_at"]

    def validate(self, attrs):
        min_temp = attrs.get(
            "min_temp",
            self.instance.min_temp if self.instance is not None else 2.0,
        )
        max_temp = attrs.get(
            "max_temp",
            self.instance.max_temp if self.instance is not None else 8.0,
        )
        period_seconds = attrs.get(
            "period_seconds",
            self.instance.period_seconds if self.instance is not None else 1200,
        )
        sim_interval = attrs.get(
            "simulation_interval_seconds",
            self.instance.simulation_interval_seconds if self.instance is not None else 20,
        )
        if min_temp >= max_temp:
            raise serializers.ValidationError(
                {"min_temp": "La température minimale doit être strictement inférieure au maximum."}
            )
        if period_seconds < 1:
            raise serializers.ValidationError(
                {"period_seconds": "La période doit être supérieure ou égale à 1 seconde."}
            )
        if sim_interval < 1:
            raise serializers.ValidationError(
                {"simulation_interval_seconds": "L'intervalle de simulation doit être >= 1 seconde."}
            )
        return attrs


class SensorReleveSerializer(serializers.Serializer):
    temperature = serializers.FloatField(required=True, min_value=-50.0, max_value=100.0)
    humidity = serializers.FloatField(required=True, min_value=0.0, max_value=100.0)
    device_uid = serializers.CharField(required=False, allow_blank=False, max_length=64)

    def validate_temperature(self, value):
        if isinstance(self.initial_data.get("temperature"), bool):
            raise serializers.ValidationError("La température doit être un nombre.")
        return value

    def validate_humidity(self, value):
        if isinstance(self.initial_data.get("humidity"), bool):
            raise serializers.ValidationError("L'humidité doit être un nombre.")
        return value
