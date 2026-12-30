from datetime import timedelta
import logging
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.utils import timezone
import telebot
from .models import (
    Incident,
    Notification,
    Operateur,
    Reglages,
    RoleChoices,
    SourceChoices,
)

logger = logging.getLogger(__name__)
User = get_user_model()

ESCALATION_RULES = (
    (1, RoleChoices.TECHNICIAN, 0),
    (2, RoleChoices.MANAGER, 3600),
    (3, RoleChoices.CEO, 7200),
)

ESCALATION_COUNT_THRESHOLDS = {
    1: 1,
    2: 4,
    3: 7,
}

ROLE_EMAIL_SETTING_MAP = {
    RoleChoices.TECHNICIAN: "EMAIL_TECHNICIAN",
    RoleChoices.MANAGER: "EMAIL_MANAGER",
    RoleChoices.CEO: "EMAIL_CEO",
}

ROLE_TELEGRAM_SETTING_MAP = {
    RoleChoices.TECHNICIAN: "TELEGRAM_TECHNICIAN_CHAT_ID",
    RoleChoices.MANAGER: "TELEGRAM_MANAGER_CHAT_ID",
    RoleChoices.CEO: "TELEGRAM_CEO_CHAT_ID",
}

DEFAULT_PENDING_TIMEOUT_SECONDS = 300


def ensure_role_groups():
    """Crée de manière idempotente les groupes Django TECHNICIAN, MANAGER et CEO."""
    for role in (RoleChoices.TECHNICIAN, RoleChoices.MANAGER, RoleChoices.CEO):
        Group.objects.get_or_create(name=role)


def _is_valid_email(value):
    if not value:
        return False
    try:
        validate_email(value)
        return True
    except DjangoValidationError:
        return False


def resolve_user_role(user):
    """Résout le rôle hiérarchique d'un utilisateur (Operateur prioritaire puis Group)."""
    if user is None or not getattr(user, "is_authenticated", False):
        return RoleChoices.TECHNICIAN
    op_role = (
        Operateur.objects.filter(user=user).values_list("role", flat=True).first()
    )
    if op_role in (RoleChoices.TECHNICIAN, RoleChoices.MANAGER, RoleChoices.CEO):
        return op_role
    group_names = set(user.groups.values_list("name", flat=True))
    for role in (RoleChoices.CEO, RoleChoices.MANAGER, RoleChoices.TECHNICIAN):
        if role in group_names:
            return role
    return RoleChoices.TECHNICIAN


def get_email_recipients(role):
    """Retourne [(email, user|None), ...] selon Operateur / membres actifs du groupe ou fallback .env."""
    group, _ = Group.objects.get_or_create(name=role)
    recipients = []
    seen = set()

    operateurs = (
        Operateur.objects.select_related("user")
        .filter(role=role, user__is_active=True)
        .order_by("id")
    )
    for op in operateurs:
        email = (op.email or op.user.email or "").strip()
        lower_email = email.lower()
        if _is_valid_email(email) and lower_email not in seen:
            seen.add(lower_email)
            recipients.append((email, op.user))

    active_users = User.objects.filter(groups=group, is_active=True).order_by("id")
    for user in active_users:
        email = (user.email or "").strip()
        lower_email = email.lower()
        if _is_valid_email(email) and lower_email not in seen:
            seen.add(lower_email)
            recipients.append((email, user))

    if recipients:
        return recipients

    setting_name = ROLE_EMAIL_SETTING_MAP.get(role)
    fallback_email = (getattr(settings, setting_name, "") or "").strip() if setting_name else ""
    if _is_valid_email(fallback_email):
        return [(fallback_email, None)]
    return []


def get_telegram_recipients(role):
    """Retourne [(chat_id, user|None), ...] selon Operateur ou fallback .env."""
    recipients = []
    seen = set()

    operateurs = (
        Operateur.objects.select_related("user")
        .filter(role=role, user__is_active=True)
        .order_by("id")
    )
    for op in operateurs:
        chat_id = (op.telegram_chat_id or "").strip()
        if chat_id and chat_id not in seen:
            seen.add(chat_id)
            recipients.append((chat_id, op.user))

    if recipients:
        return recipients

    setting_name = ROLE_TELEGRAM_SETTING_MAP.get(role)
    chat_id = (getattr(settings, setting_name, "") or "").strip() if setting_name else ""
    if chat_id:
        return [(chat_id, None)]
    return []


def _get_sender_email():
    default_from = (getattr(settings, "DEFAULT_FROM_EMAIL", "") or "").strip()
    if default_from:
        return default_from
    mailers = getattr(settings, "MAILERS", {})
    return (
        mailers.get("default", {}).get("OPTIONS", {}).get("username", "") or ""
    ).strip()


def _sanitize_error(exc):
    """Masque d'éventuels secrets dans le texte d'erreur avant journalisation."""
    detail = f"{type(exc).__name__}: {exc}"
    secrets = [
        (getattr(settings, "TELEGRAM_TOKEN", "") or "").strip(),
        (
            getattr(settings, "MAILERS", {})
            .get("default", {})
            .get("OPTIONS", {})
            .get("password", "")
            or ""
        ).strip(),
    ]
    for secret in secrets:
        if secret:
            detail = detail.replace(secret, "***")
    return detail[:1000]


def _format_duration_human(total_seconds):
    sec = max(0, int(total_seconds))
    hours, rem = divmod(sec, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _deliver_notification(
    *,
    incident,
    measurement=None,
    notification_type,
    escalation_level,
    recipient_role,
    channel,
    recipient_address,
    recipient_user,
    subject,
    message,
):
    """Envoie et journalise de façon idempotente une notification sur un canal donné."""
    if not recipient_address:
        return None

    measurement_filter = {"measurement": measurement} if measurement is not None else {}

    if channel == Notification.Channel.SIMULATION:
        already_simulated = Notification.objects.filter(
            incident=incident,
            notification_type=notification_type,
            escalation_level=escalation_level,
            recipient_role=recipient_role,
            channel=Notification.Channel.SIMULATION,
            delivery_status=Notification.DeliveryStatus.SIMULATED,
            **measurement_filter,
        ).exists()
        if already_simulated:
            return None
        return Notification.objects.create(
            incident=incident,
            measurement=measurement,
            recipient_user=recipient_user,
            notification_type=notification_type,
            escalation_level=escalation_level,
            recipient_role=recipient_role,
            channel=Notification.Channel.SIMULATION,
            recipient_address=recipient_address,
            message=message,
            delivery_status=Notification.DeliveryStatus.SIMULATED,
            completed_at=timezone.now(),
            error_detail="",
        )

    already_sent = Notification.objects.filter(
        incident=incident,
        notification_type=notification_type,
        escalation_level=escalation_level,
        channel=channel,
        recipient_address=recipient_address,
        delivery_status=Notification.DeliveryStatus.SENT,
        **measurement_filter,
    ).exists()
    if already_sent:
        return None

    pending_timeout = getattr(
        settings,
        "NOTIFICATION_PENDING_TIMEOUT_SECONDS",
        DEFAULT_PENDING_TIMEOUT_SECONDS,
    )
    stale_cutoff = timezone.now() - timedelta(seconds=pending_timeout)
    Notification.objects.filter(
        incident=incident,
        notification_type=notification_type,
        escalation_level=escalation_level,
        channel=channel,
        recipient_address=recipient_address,
        delivery_status=Notification.DeliveryStatus.PENDING,
        attempted_at__lte=stale_cutoff,
        **measurement_filter,
    ).update(
        delivery_status=Notification.DeliveryStatus.FAILED,
        completed_at=timezone.now(),
        error_detail="Tentative PENDING expirée (interruption inattendue).",
    )

    if measurement is None and Notification.objects.filter(
        incident=incident,
        notification_type=notification_type,
        escalation_level=escalation_level,
        channel=channel,
        recipient_address=recipient_address,
        delivery_status=Notification.DeliveryStatus.PENDING,
    ).exists():
        return None

    try:
        with transaction.atomic():
            notif = Notification.objects.create(
                incident=incident,
                measurement=measurement,
                recipient_user=recipient_user,
                notification_type=notification_type,
                escalation_level=escalation_level,
                recipient_role=recipient_role,
                channel=channel,
                recipient_address=recipient_address,
                message=message,
                delivery_status=Notification.DeliveryStatus.PENDING,
            )
    except IntegrityError:
        return None

    try:
        if channel == Notification.Channel.EMAIL:
            sender_email = _get_sender_email()
            if not sender_email:
                raise ValueError("Expéditeur Gmail (DEFAULT_FROM_EMAIL) non configuré.")
            send_mail(
                subject,
                message,
                sender_email,
                [recipient_address],
            )
        elif channel == Notification.Channel.TELEGRAM:
            token = (getattr(settings, "TELEGRAM_TOKEN", "") or "").strip()
            if not token:
                raise ValueError("TELEGRAM_TOKEN non configuré.")
            bot = telebot.TeleBot(token)
            bot.send_message(recipient_address, message)
        else:
            raise ValueError(f"Canal de notification non supporté : {channel}")
    except Exception as exc:
        sanitized = _sanitize_error(exc)
        logger.warning(
            "Échec d'envoi %s (incident #%s, niveau %s): %s",
            channel,
            incident.pk,
            escalation_level,
            sanitized,
        )
        Notification.objects.filter(
            pk=notif.pk,
            delivery_status=Notification.DeliveryStatus.PENDING,
        ).update(
            delivery_status=Notification.DeliveryStatus.FAILED,
            completed_at=timezone.now(),
            error_detail=sanitized,
        )
        return Notification.objects.get(pk=notif.pk)

    Notification.objects.filter(
        pk=notif.pk,
        delivery_status=Notification.DeliveryStatus.PENDING,
    ).update(
        delivery_status=Notification.DeliveryStatus.SENT,
        completed_at=timezone.now(),
        error_detail="",
    )
    return Notification.objects.get(pk=notif.pk)


def _build_alert_message(incident, role, level, *, measurement=None, now=None):
    fridge = incident.refrigerator
    current_time = now or timezone.now()
    elapsed = max(0, int((current_time - incident.opened_at).total_seconds()))
    current_temp = (
        measurement.temperature if measurement is not None else incident.max_temp_observed
    )
    base_url = (getattr(settings, "APP_BASE_URL", "http://127.0.0.1:8000") or "").rstrip("/")
    incident_url = f"{base_url}/archivage/?incident={incident.pk}&source={incident.source}"
    return (
        f"[Alerte N{level} - {role}] Réfrigérateur {fridge.code} ({fridge.name}) : "
        f"T°={current_temp:.1f} °C hors plage ({fridge.min_temp}..{fridge.max_temp} °C), "
        f"début={incident.opened_at.strftime('%Y-%m-%d %H:%M:%S UTC')}, "
        f"durée={_format_duration_human(elapsed)}, "
        f"min/max={incident.min_temp_observed:.1f}..{incident.max_temp_observed:.1f} °C, "
        f"relevés={incident.out_of_range_count}, incident #{incident.pk} — {incident_url}"
    )


def _build_resolution_message(incident):
    fridge = incident.refrigerator
    base_url = (getattr(settings, "APP_BASE_URL", "http://127.0.0.1:8000") or "").rstrip("/")
    incident_url = f"{base_url}/archivage/?incident={incident.pk}&source={incident.source}"
    return (
        f"[Retour à la normale] Réfrigérateur {fridge.code} ({fridge.name}) : "
        f"incident #{incident.pk} clôturé automatiquement "
        f"(début={incident.opened_at.strftime('%Y-%m-%d %H:%M:%S UTC')}, "
        f"durée={_format_duration_human(incident.duration_seconds or 0)}, "
        f"plage {fridge.min_temp}..{fridge.max_temp} °C) — {incident_url}"
    )


def _send_real_for_role(*, incident, measurement, level, role, subject, message):
    sent_count = 0
    for email_address, user in get_email_recipients(role):
        result = _deliver_notification(
            incident=incident,
            measurement=measurement,
            notification_type=Notification.NotificationType.ALERT,
            escalation_level=level,
            recipient_role=role,
            channel=Notification.Channel.EMAIL,
            recipient_address=email_address,
            recipient_user=user,
            subject=subject,
            message=message,
        )
        if result and result.delivery_status == Notification.DeliveryStatus.SENT:
            sent_count += 1

    for chat_id, user in get_telegram_recipients(role):
        result = _deliver_notification(
            incident=incident,
            measurement=measurement,
            notification_type=Notification.NotificationType.ALERT,
            escalation_level=level,
            recipient_role=role,
            channel=Notification.Channel.TELEGRAM,
            recipient_address=chat_id,
            recipient_user=user,
            subject=subject,
            message=message,
        )
        if result and result.delivery_status == Notification.DeliveryStatus.SENT:
            sent_count += 1

    return sent_count


def process_incident_escalations(incident, now=None, measurement=None):
    """Vérifie et déclenche les paliers d'escalade dus pour un incident OPEN."""
    incident.refresh_from_db()
    if incident.status != Incident.Status.OPEN:
        return 0

    current_time = now or timezone.now()
    elapsed_seconds = (current_time - incident.opened_at).total_seconds()
    highest_reached_level = incident.escalation_level
    sent_count = 0

    reglages = Reglages.get_solo()
    is_sim_incident = incident.source == SourceChoices.SIMULATION

    if is_sim_incident and incident.out_of_range_count == 1 and reglages.demo_alerts_once and not incident.is_demo_alert_incident:
        Incident.objects.filter(pk=incident.pk).update(is_demo_alert_incident=True)
        incident.is_demo_alert_incident = True

    for level, role, threshold_seconds in ESCALATION_RULES:
        required_count = ESCALATION_COUNT_THRESHOLDS.get(level)
        if elapsed_seconds < threshold_seconds and (
            required_count is None or incident.out_of_range_count < required_count
        ):
            continue

        if level > highest_reached_level:
            highest_reached_level = level

        subject = f"Alerte ThermoCare N{level} - {incident.refrigerator.code}"
        message = _build_alert_message(
            incident, role, level, measurement=measurement, now=current_time
        )

        should_send_demo_real = (
            is_sim_incident
            and incident.is_demo_alert_incident
            and (
                (level == 1 and incident.out_of_range_count == 1)
                or (level == 2 and incident.out_of_range_count == 4)
                or (level == 3 and incident.out_of_range_count == 7)
            )
        )

        if (is_sim_incident and not should_send_demo_real) or (
            not is_sim_incident and not reglages.alertes_reelles
        ):
            _deliver_notification(
                incident=incident,
                measurement=measurement,
                notification_type=Notification.NotificationType.ALERT,
                escalation_level=level,
                recipient_role=role,
                channel=Notification.Channel.SIMULATION,
                recipient_address="simulation",
                recipient_user=None,
                subject=subject,
                message=message,
            )
            continue

        sent_count += _send_real_for_role(
            incident=incident,
            measurement=measurement,
            level=level,
            role=role,
            subject=subject,
            message=message,
        )

    if is_sim_incident and incident.is_demo_alert_incident and incident.out_of_range_count >= 7:
        Reglages.objects.filter(pk=reglages.pk, demo_alerts_once=True).update(
            demo_alerts_once=False
        )

    if highest_reached_level > incident.escalation_level:
        Incident.objects.filter(
            pk=incident.pk,
            escalation_level__lt=highest_reached_level,
        ).update(escalation_level=highest_reached_level)
        incident.refresh_from_db()

    return sent_count


def send_resolution_notifications(incident):
    """Envoie la notification Retour à la normale aux destinataires alertés avec succès."""
    incident.refresh_from_db()
    if incident.status != Incident.Status.CLOSED:
        return 0

    sent_alerts = (
        Notification.objects.filter(
            incident=incident,
            notification_type=Notification.NotificationType.ALERT,
            delivery_status=Notification.DeliveryStatus.SENT,
        )
        .select_related("recipient_user")
        .order_by("escalation_level", "id")
    )

    unique_targets = {}
    for alert in sent_alerts:
        key = (alert.channel, alert.recipient_address)
        if key not in unique_targets:
            unique_targets[key] = alert

    if not unique_targets:
        return 0

    subject = f"Retour à la normale - {incident.refrigerator.code}"
    message = _build_resolution_message(incident)
    sent_count = 0

    for alert in unique_targets.values():
        result = _deliver_notification(
            incident=incident,
            notification_type=Notification.NotificationType.RESOLUTION,
            escalation_level=0,
            recipient_role=alert.recipient_role,
            channel=alert.channel,
            recipient_address=alert.recipient_address,
            recipient_user=alert.recipient_user,
            subject=subject,
            message=message,
        )
        if result and result.delivery_status == Notification.DeliveryStatus.SENT:
            sent_count += 1

    return sent_count
