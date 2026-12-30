from django import forms
from django.contrib import admin
from django.contrib.auth.models import Group
from .models import (
    Acknowledgment,
    Comment,
    Incident,
    Measurement,
    Notification,
    Operateur,
    Refrigerator,
    Reglages,
    RoleChoices,
    Sensor,
)


class _ReadOnlyLogAdmin(admin.ModelAdmin):
    """Base lecture seule pour préserver la traçabilité et les contraintes SQL."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class _ReadOnlyIncidentInline(admin.TabularInline):
    """Inline strictement en lecture seule pour afficher ACK et commentaires liés."""

    extra = 0
    can_delete = False
    show_change_link = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class AcknowledgmentInline(_ReadOnlyIncidentInline):
    model = Acknowledgment
    fields = ("id", "user", "role_at_ack", "note", "acknowledged_at")
    readonly_fields = fields


class CommentInline(_ReadOnlyIncidentInline):
    model = Comment
    fields = ("id", "user", "content", "created_at")
    readonly_fields = fields


class RefrigeratorAdminForm(forms.ModelForm):
    """Valide explicitement min_temp < max_temp dans le formulaire Django Admin."""

    class Meta:
        model = Refrigerator
        fields = "__all__"

    def clean(self):
        cleaned_data = super().clean()
        min_temp = cleaned_data.get("min_temp")
        max_temp = cleaned_data.get("max_temp")
        if min_temp is not None and max_temp is not None and min_temp >= max_temp:
            raise forms.ValidationError(
                "La température minimale doit être strictement inférieure à la température maximale."
            )
        return cleaned_data


@admin.register(Refrigerator)
class RefrigeratorAdmin(admin.ModelAdmin):
    form = RefrigeratorAdminForm
    list_display = (
        "code",
        "name",
        "location",
        "min_temp",
        "max_temp",
        "is_active",
        "created_at",
    )
    list_filter = ("is_active",)
    search_fields = ("code", "name", "location")
    readonly_fields = ("created_at",)
    ordering = ("code",)


@admin.register(Sensor)
class SensorAdmin(admin.ModelAdmin):
    list_display = (
        "device_uid",
        "refrigerator",
        "sensor_type",
        "is_active",
        "last_seen_at",
        "created_at",
    )
    list_filter = ("is_active", "sensor_type", "refrigerator")
    search_fields = ("device_uid", "refrigerator__code", "refrigerator__name")
    list_select_related = ("refrigerator",)
    readonly_fields = ("last_seen_at", "created_at")
    ordering = ("device_uid",)


@admin.register(Measurement)
class MeasurementAdmin(_ReadOnlyLogAdmin):
    list_display = (
        "id",
        "refrigerator",
        "sensor",
        "temperature",
        "humidity",
        "source",
        "recorded_at",
    )
    list_filter = ("source", "refrigerator", "sensor", "recorded_at")
    search_fields = ("refrigerator__code", "sensor__device_uid")
    list_select_related = ("refrigerator", "sensor")
    readonly_fields = (
        "id",
        "refrigerator",
        "sensor",
        "temperature",
        "humidity",
        "source",
        "recorded_at",
    )
    ordering = ("-recorded_at", "-id")


@admin.register(Incident)
class IncidentAdmin(_ReadOnlyLogAdmin):
    list_display = (
        "id",
        "refrigerator",
        "source",
        "status",
        "severity",
        "escalation_level",
        "is_acknowledged",
        "opened_at",
        "closed_at",
        "duration_seconds",
    )
    list_filter = (
        "source",
        "status",
        "severity",
        "is_acknowledged",
        "escalation_level",
        "refrigerator",
    )
    search_fields = ("id", "refrigerator__code", "refrigerator__name")
    list_select_related = ("refrigerator", "closed_by", "archived_by")
    readonly_fields = (
        "id",
        "refrigerator",
        "source",
        "status",
        "severity",
        "escalation_level",
        "is_acknowledged",
        "opened_at",
        "closed_at",
        "closed_by",
        "archived_at",
        "archived_by",
        "duration_seconds",
        "trigger_temp",
        "min_temp_observed",
        "max_temp_observed",
        "out_of_range_count",
        "is_demo_alert_incident",
    )
    inlines = (AcknowledgmentInline, CommentInline)
    ordering = ("-opened_at", "-id")


@admin.register(Acknowledgment)
class AcknowledgmentAdmin(_ReadOnlyLogAdmin):
    list_display = (
        "id",
        "incident",
        "user",
        "role_at_ack",
        "note",
        "acknowledged_at",
    )
    list_filter = ("role_at_ack", "acknowledged_at")
    search_fields = (
        "incident__id",
        "incident__refrigerator__code",
        "user__username",
        "note",
    )
    list_select_related = ("incident", "incident__refrigerator", "user")
    readonly_fields = (
        "id",
        "incident",
        "user",
        "role_at_ack",
        "note",
        "acknowledged_at",
    )
    ordering = ("-acknowledged_at", "-id")


@admin.register(Comment)
class CommentAdmin(_ReadOnlyLogAdmin):
    list_display = ("id", "incident", "user", "created_at")
    list_filter = ("created_at",)
    search_fields = (
        "incident__id",
        "incident__refrigerator__code",
        "user__username",
        "content",
    )
    list_select_related = ("incident", "incident__refrigerator", "user")
    readonly_fields = ("id", "incident", "user", "content", "created_at")
    ordering = ("-created_at", "-id")


@admin.register(Notification)
class NotificationAdmin(_ReadOnlyLogAdmin):
    list_display = (
        "id",
        "incident",
        "measurement",
        "notification_type",
        "escalation_level",
        "recipient_role",
        "channel",
        "recipient_address",
        "delivery_status",
        "attempted_at",
        "completed_at",
    )
    list_filter = (
        "notification_type",
        "delivery_status",
        "channel",
        "recipient_role",
        "escalation_level",
    )
    search_fields = (
        "incident__id",
        "incident__refrigerator__code",
        "recipient_address",
        "recipient_user__username",
    )
    list_select_related = ("incident", "incident__refrigerator", "measurement", "recipient_user")
    readonly_fields = (
        "id",
        "incident",
        "measurement",
        "recipient_user",
        "notification_type",
        "escalation_level",
        "recipient_role",
        "channel",
        "recipient_address",
        "message",
        "delivery_status",
        "error_detail",
        "attempted_at",
        "completed_at",
    )
    ordering = ("-attempted_at", "-id")


class ReglagesAdminForm(forms.ModelForm):
    """Valide les seuils et intervalles de mesure / simulation dans Django Admin."""

    class Meta:
        model = Reglages
        fields = "__all__"

    def clean(self):
        cleaned_data = super().clean()
        min_temp = cleaned_data.get("min_temp")
        max_temp = cleaned_data.get("max_temp")
        period_seconds = cleaned_data.get("period_seconds")
        sim_interval = cleaned_data.get("simulation_interval_seconds")

        if min_temp is not None and max_temp is not None and min_temp >= max_temp:
            raise forms.ValidationError(
                "La température minimale doit être strictement inférieure à la température maximale."
            )
        if period_seconds is not None and period_seconds < 1:
            raise forms.ValidationError(
                "La période de mesure doit être supérieure ou égale à 1 seconde."
            )
        if sim_interval is not None and sim_interval < 1:
            raise forms.ValidationError(
                "L'intervalle de simulation doit être supérieur ou égal à 1 seconde."
            )
        return cleaned_data


@admin.register(Operateur)
class OperateurAdmin(admin.ModelAdmin):
    list_display = ("user", "role", "email", "telegram_chat_id", "created_at")
    list_filter = ("role",)
    search_fields = ("user__username", "email", "telegram_chat_id")
    list_select_related = ("user",)
    readonly_fields = ("created_at",)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        for role_choice in (RoleChoices.TECHNICIAN, RoleChoices.MANAGER, RoleChoices.CEO):
            Group.objects.get_or_create(name=role_choice)
        group = Group.objects.get(name=obj.role)
        obj.user.groups.set([group])
        if obj.email and obj.user.email != obj.email:
            obj.user.email = obj.email
            obj.user.save(update_fields=["email"])


@admin.register(Reglages)
class ReglagesAdmin(admin.ModelAdmin):
    form = ReglagesAdminForm
    list_display = (
        "id",
        "min_temp",
        "max_temp",
        "period_seconds",
        "simulation_enabled",
        "simulation_interval_seconds",
        "alertes_reelles",
        "demo_alerts_once",
        "updated_at",
    )
    readonly_fields = ("last_simulation_step_at", "updated_at")

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        Refrigerator.objects.filter(is_active=True).update(
            min_temp=obj.min_temp,
            max_temp=obj.max_temp,
        )
