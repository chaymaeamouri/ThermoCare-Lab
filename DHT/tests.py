import csv
from datetime import timedelta
from io import StringIO
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from django.conf import settings as django_settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import RequestFactory, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase
from .admin import (
    AcknowledgmentInline,
    CommentInline,
    RefrigeratorAdminForm,
    ReglagesAdminForm,
)
from .ml_features_c1 import FEATURE_NAMES, compute_c1_features_from_pair
from .ml_service import clear_c1_model_cache, load_c1_artifact, predict_temperature_15m
from .mqtt_subscriber import build_mqtt_client, process_mqtt_message, run_mqtt_subscriber
from .models import (
    Acknowledgment,
    Comment,
    Dht11,
    Incident,
    Measurement,
    Notification,
    Operateur,
    Refrigerator,
    Reglages,
    RoleChoices,
    Sensor,
    SourceChoices,
)
from .notifications import (
    ESCALATION_RULES,
    ensure_role_groups,
    get_email_recipients,
    get_telegram_recipients,
    process_incident_escalations,
    send_resolution_notifications,
)
from .services import (
    InactiveEntityError,
    MqttPayloadError,
    SensorNotFoundError,
    ingest_measurement,
    parse_mqtt_measurement_payload,
    process_measurement_incident,
)

User = get_user_model()


TEST_SETTINGS = {
    "DEFAULT_FROM_EMAIL": "sender@example.com",
    "EMAIL_TECHNICIAN": "tech-fallback@example.com",
    "EMAIL_MANAGER": "manager-fallback@example.com",
    "EMAIL_CEO": "ceo-fallback@example.com",
    "TELEGRAM_TOKEN": "fake-telegram-token-secret",
    "TELEGRAM_TECHNICIAN_CHAT_ID": "1001",
    "TELEGRAM_MANAGER_CHAT_ID": "1002",
    "TELEGRAM_CEO_CHAT_ID": "1003",
    "NOTIFICATION_PENDING_TIMEOUT_SECONDS": 300,
}


@override_settings(**TEST_SETTINGS)
class ColdChainNotificationTests(APITestCase):
    def test_email_recipient_resolution_prefers_active_group_users_over_env_fallback(self):
        tech_group, _ = Group.objects.get_or_create(name=RoleChoices.TECHNICIAN)
        active_tech = User.objects.create_user(
            username="tech_active",
            email="active.tech@example.com",
            password="pass",
            is_active=True,
        )
        inactive_tech = User.objects.create_user(
            username="tech_inactive",
            email="inactive.tech@example.com",
            password="pass",
            is_active=False,
        )
        invalid_email_tech = User.objects.create_user(
            username="tech_bad_email",
            email="not-an-email",
            password="pass",
            is_active=True,
        )
        tech_group.user_set.add(active_tech, inactive_tech, invalid_email_tech)

        tech_recipients = get_email_recipients(RoleChoices.TECHNICIAN)
        self.assertEqual(tech_recipients, [("active.tech@example.com", active_tech)])

        manager_recipients = get_email_recipients(RoleChoices.MANAGER)
        self.assertEqual(manager_recipients, [("manager-fallback@example.com", None)])

    def test_telegram_recipients_by_role(self):
        self.assertEqual(get_telegram_recipients(RoleChoices.TECHNICIAN), [("1001", None)])
        self.assertEqual(get_telegram_recipients(RoleChoices.MANAGER), [("1002", None)])
        self.assertEqual(get_telegram_recipients(RoleChoices.CEO), [("1003", None)])

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_immediate_technician_alert_on_incident_open(
        self, mock_send_mail, mock_telebot
    ):
        normal_resp = self.client.post(
            "/post/", {"temperature": 5.0, "humidity": 50.0}, format="json"
        )
        self.assertEqual(normal_resp.status_code, status.HTTP_201_CREATED)
        mock_send_mail.assert_not_called()
        mock_telebot.assert_not_called()

        alert_resp = self.client.post(
            "/post/", {"temperature": 10.0, "humidity": 55.0}, format="json"
        )
        self.assertEqual(alert_resp.status_code, status.HTTP_201_CREATED)

        incident = Incident.objects.get()
        self.assertEqual(incident.escalation_level, 1)
        mock_send_mail.assert_called_once()
        self.assertEqual(mock_send_mail.call_args.args[3], ["tech-fallback@example.com"])
        mock_telebot.assert_called_once_with("fake-telegram-token-secret")
        mock_telebot.return_value.send_message.assert_called_once()
        self.assertEqual(
            mock_telebot.return_value.send_message.call_args.args[0], "1001"
        )

        notifs = Notification.objects.filter(incident=incident).order_by("id")
        self.assertEqual(notifs.count(), 2)
        self.assertTrue(all(n.delivery_status == Notification.DeliveryStatus.SENT for n in notifs))
        self.assertTrue(all(n.completed_at is not None for n in notifs))
        self.assertTrue(all(n.escalation_level == 1 for n in notifs))

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_escalation_manager_at_1h_and_ceo_at_2h(
        self, mock_send_mail, mock_telebot
    ):
        self.client.post("/post/", {"temperature": 9.5, "humidity": 50.0}, format="json")
        incident = Incident.objects.get()
        self.assertEqual(mock_send_mail.call_count, 1)

        # À +30 min : aucune nouvelle alerte
        process_incident_escalations(
            incident, now=incident.opened_at + timedelta(minutes=30)
        )
        self.assertEqual(mock_send_mail.call_count, 1)
        self.assertEqual(incident.escalation_level, 1)

        # À +61 min : déclenche niveau 2 (MANAGER) sans renvoyer niveau 1
        process_incident_escalations(
            incident, now=incident.opened_at + timedelta(minutes=61)
        )
        incident.refresh_from_db()
        self.assertEqual(incident.escalation_level, 2)
        self.assertEqual(mock_send_mail.call_count, 2)
        self.assertEqual(
            mock_send_mail.call_args.args[3], ["manager-fallback@example.com"]
        )
        self.assertEqual(
            mock_telebot.return_value.send_message.call_args.args[0], "1002"
        )

        # À +121 min : déclenche niveau 3 (CEO) sans renvoyer N1 ni N2
        process_incident_escalations(
            incident, now=incident.opened_at + timedelta(minutes=121)
        )
        incident.refresh_from_db()
        self.assertEqual(incident.escalation_level, 3)
        self.assertEqual(mock_send_mail.call_count, 3)
        self.assertEqual(mock_send_mail.call_args.args[3], ["ceo-fallback@example.com"])
        self.assertEqual(
            mock_telebot.return_value.send_message.call_args.args[0], "1003"
        )

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_escalation_continues_even_after_ack(self, mock_send_mail, mock_telebot):
        user = User.objects.create_user(username="tech_ack", password="secret")
        self.client.post("/post/", {"temperature": 1.0, "humidity": 50.0}, format="json")
        incident = Incident.objects.get()

        Acknowledgment.objects.create(
            incident=incident,
            user=user,
            role_at_ack=RoleChoices.TECHNICIAN,
            note="Pris en charge",
        )
        Incident.objects.filter(pk=incident.pk).update(is_acknowledged=True)

        process_incident_escalations(
            incident, now=incident.opened_at + timedelta(hours=2, minutes=5)
        )
        incident.refresh_from_db()
        self.assertTrue(incident.is_acknowledged)
        self.assertEqual(incident.status, Incident.Status.OPEN)
        self.assertEqual(incident.escalation_level, 3)
        self.assertEqual(
            Notification.objects.filter(
                incident=incident,
                notification_type=Notification.NotificationType.ALERT,
                delivery_status=Notification.DeliveryStatus.SENT,
            ).count(),
            6,
        )

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_closed_incident_does_not_escalate_and_no_duplicate_sent(
        self, mock_send_mail, mock_telebot
    ):
        self.client.post("/post/", {"temperature": 10.0, "humidity": 50.0}, format="json")
        incident = Incident.objects.get()

        # Répétition avant 1 h -> aucun doublon SENT
        process_incident_escalations(
            incident, now=incident.opened_at + timedelta(minutes=10)
        )
        self.assertEqual(mock_send_mail.call_count, 1)

        # Fermeture puis tentative d'escalade à +3 h -> aucun envoi N2/N3
        self.client.post("/post/", {"temperature": 5.0, "humidity": 50.0}, format="json")
        incident.refresh_from_db()
        self.assertEqual(incident.status, Incident.Status.CLOSED)
        calls_before = mock_send_mail.call_count
        process_incident_escalations(
            incident, now=incident.opened_at + timedelta(hours=3)
        )
        self.assertEqual(mock_send_mail.call_count, calls_before)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_retry_after_failed_creates_new_row_without_overwriting_history(
        self, mock_send_mail, mock_telebot
    ):
        mock_send_mail.side_effect = RuntimeError("SMTP temporarily down")
        response = self.client.post(
            "/post/", {"temperature": 10.0, "humidity": 50.0}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        incident = Incident.objects.get()
        failed_email = Notification.objects.get(
            incident=incident, channel=Notification.Channel.EMAIL
        )
        self.assertEqual(failed_email.delivery_status, Notification.DeliveryStatus.FAILED)
        self.assertIsNotNone(failed_email.completed_at)
        self.assertIn("SMTP temporarily down", failed_email.error_detail)

        # Réessai avec SMTP rétabli : crée une nouvelle ligne SENT et garde l'historique FAILED
        mock_send_mail.side_effect = None
        process_incident_escalations(incident)

        email_notifs = Notification.objects.filter(
            incident=incident,
            channel=Notification.Channel.EMAIL,
            escalation_level=1,
        ).order_by("id")
        self.assertEqual(email_notifs.count(), 2)
        self.assertEqual(email_notifs[0].delivery_status, Notification.DeliveryStatus.FAILED)
        self.assertEqual(email_notifs[1].delivery_status, Notification.DeliveryStatus.SENT)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_stale_pending_recovery_and_active_pending_protection(
        self, mock_send_mail, mock_telebot
    ):
        frigo = Refrigerator.objects.get(code="FRIGO-01")
        incident = Incident.objects.create(
            refrigerator=frigo,
            status=Incident.Status.OPEN,
            severity=Incident.Severity.HIGH_TEMP,
            trigger_temp=10.0,
            min_temp_observed=10.0,
            max_temp_observed=10.0,
        )

        # 1) PENDING actif (récent) : bloque un envoi simultané pour EMAIL N1
        active_pending = Notification.objects.create(
            incident=incident,
            notification_type=Notification.NotificationType.ALERT,
            escalation_level=1,
            recipient_role=RoleChoices.TECHNICIAN,
            channel=Notification.Channel.EMAIL,
            recipient_address="tech-fallback@example.com",
            message="en cours",
            delivery_status=Notification.DeliveryStatus.PENDING,
        )
        process_incident_escalations(incident)
        mock_send_mail.assert_not_called()
        active_pending.refresh_from_db()
        self.assertEqual(active_pending.delivery_status, Notification.DeliveryStatus.PENDING)

        # 2) PENDING abandonné (expiré > 300s) : bascule en FAILED puis nouvelle tentative SENT
        old_time = timezone.now() - timedelta(minutes=10)
        Notification.objects.filter(pk=active_pending.pk).update(attempted_at=old_time)
        process_incident_escalations(incident)

        active_pending.refresh_from_db()
        self.assertEqual(active_pending.delivery_status, Notification.DeliveryStatus.FAILED)
        self.assertIsNotNone(active_pending.completed_at)
        mock_send_mail.assert_called_once()

        email_notifs = Notification.objects.filter(
            incident=incident,
            channel=Notification.Channel.EMAIL,
            escalation_level=1,
        ).order_by("id")
        self.assertEqual(email_notifs.count(), 2)
        self.assertEqual(email_notifs[1].delivery_status, Notification.DeliveryStatus.SENT)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_management_command_is_idempotent_and_isolates_errors(
        self, mock_send_mail, mock_telebot
    ):
        frigo1 = Refrigerator.objects.get(code="FRIGO-01")
        frigo2 = Refrigerator.objects.create(
            code="FRIGO-02", name="Frigo 2", min_temp=2.0, max_temp=8.0
        )
        old_opened = timezone.now() - timedelta(hours=2, minutes=10)

        inc1 = Incident.objects.create(
            refrigerator=frigo1,
            status=Incident.Status.OPEN,
            severity=Incident.Severity.HIGH_TEMP,
            trigger_temp=10.0,
            min_temp_observed=10.0,
            max_temp_observed=10.0,
        )
        inc2 = Incident.objects.create(
            refrigerator=frigo2,
            status=Incident.Status.OPEN,
            severity=Incident.Severity.LOW_TEMP,
            trigger_temp=0.5,
            min_temp_observed=0.5,
            max_temp_observed=0.5,
        )
        Incident.objects.filter(pk__in=[inc1.pk, inc2.pk]).update(opened_at=old_opened)

        out = StringIO()
        with patch(
            "DHT.management.commands.check_incident_escalations.process_incident_escalations",
            side_effect=[RuntimeError("incident 1 error"), process_incident_escalations(inc2)],
        ):
            call_command("check_incident_escalations", stdout=out, stderr=StringIO())

        self.assertTrue(
            Group.objects.filter(
                name__in=[RoleChoices.TECHNICIAN, RoleChoices.MANAGER, RoleChoices.CEO]
            ).count()
            == 3
        )
        inc2.refresh_from_db()
        self.assertEqual(inc2.escalation_level, 3)

        # Appel normal puis appel idempotent répété
        out1 = StringIO()
        call_command("check_incident_escalations", stdout=out1)
        sent_after_first = Notification.objects.filter(
            delivery_status=Notification.DeliveryStatus.SENT
        ).count()

        out2 = StringIO()
        call_command("check_incident_escalations", stdout=out2)
        sent_after_second = Notification.objects.filter(
            delivery_status=Notification.DeliveryStatus.SENT
        ).count()
        self.assertEqual(sent_after_first, sent_after_second)
        self.assertIn("notifications envoyées=0", out2.getvalue())

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_resolution_notification_sent_only_to_sent_alert_recipients_and_once(
        self, mock_send_mail, mock_telebot
    ):
        # Aucune résolution si aucun incident ouvert lors d'une mesure normale
        self.client.post("/post/", {"temperature": 5.0, "humidity": 50.0}, format="json")
        self.assertEqual(
            Notification.objects.filter(
                notification_type=Notification.NotificationType.RESOLUTION
            ).count(),
            0,
        )

        # Ouverture : N1 EMAIL et TELEGRAM réussissent (SENT)
        self.client.post("/post/", {"temperature": 10.0, "humidity": 50.0}, format="json")
        incident = Incident.objects.get()

        # À +65 min : N2 EMAIL échoue (FAILED), N2 TELEGRAM réussit (SENT)
        mock_send_mail.side_effect = RuntimeError("SMTP manager fail")
        process_incident_escalations(
            incident, now=incident.opened_at + timedelta(minutes=65)
        )
        mock_send_mail.side_effect = None

        # Retour à la normale : clôture et notification RESOLUTION
        mock_send_mail.reset_mock()
        mock_telebot.return_value.send_message.reset_mock()

        self.client.post("/post/", {"temperature": 5.0, "humidity": 50.0}, format="json")

        resolution_notifs = Notification.objects.filter(
            incident=incident,
            notification_type=Notification.NotificationType.RESOLUTION,
        )
        # Seuls tech-fallback@example.com (EMAIL), 1001 (TG), 1002 (TG) avaient reçu un ALERT SENT
        # manager-fallback@example.com n'a eu que FAILED donc ne reçoit PAS RESOLUTION
        targets = {(n.channel, n.recipient_address) for n in resolution_notifs}
        self.assertEqual(
            targets,
            {
                (Notification.Channel.EMAIL, "tech-fallback@example.com"),
                (Notification.Channel.TELEGRAM, "1001"),
                (Notification.Channel.TELEGRAM, "1002"),
            },
        )
        self.assertTrue(
            all(n.delivery_status == Notification.DeliveryStatus.SENT for n in resolution_notifs)
        )

        # Aucun doublon si send_resolution_notifications est rappelé
        second_count = send_resolution_notifications(incident)
        self.assertEqual(second_count, 0)
        self.assertEqual(resolution_notifs.count(), 3)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_notification_error_does_not_rollback_measurement_or_incident_and_masks_token(
        self, mock_send_mail, mock_telebot
    ):
        mock_send_mail.side_effect = RuntimeError("SMTP down")
        mock_telebot.return_value.send_message.side_effect = RuntimeError(
            "Error calling https://api.telegram.org/botfake-telegram-token-secret/sendMessage"
        )

        response = self.client.post(
            "/post/",
            {"temperature": 30.0, "humidity": 55.0},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Measurement.objects.count(), 1)
        self.assertEqual(Incident.objects.count(), 1)

        tg_notif = Notification.objects.get(channel=Notification.Channel.TELEGRAM)
        self.assertEqual(tg_notif.delivery_status, Notification.DeliveryStatus.FAILED)
        self.assertNotIn("fake-telegram-token-secret", tg_notif.error_detail)
        self.assertIn("***", tg_notif.error_detail)


@override_settings(**TEST_SETTINGS)
class LegacyCompatibilityTests(APITestCase):
    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_post_without_device_uid_uses_default_sensor_and_fridge(
        self, mock_send_mail, mock_telebot
    ):
        response = self.client.post(
            "/post/",
            {"temperature": 5.5, "humidity": 48.0},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            set(response.data.keys()),
            {"id", "temperature", "humidity", "date"},
        )

        measurement = Measurement.objects.get(pk=response.data["id"])
        default_sensor = Sensor.objects.get(device_uid="esp8266-001")
        self.assertEqual(measurement.sensor_id, default_sensor.id)
        self.assertEqual(measurement.refrigerator_id, default_sensor.refrigerator_id)
        self.assertEqual(measurement.refrigerator.code, "FRIGO-01")
        self.assertEqual(default_sensor.last_seen_at, measurement.recorded_at)
        mock_send_mail.assert_not_called()
        mock_telebot.assert_not_called()

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_post_with_valid_device_uid_uses_sensors_refrigerator(
        self, mock_send_mail, mock_telebot
    ):
        frigo2 = Refrigerator.objects.create(
            code="FRIGO-02",
            name="Réfrigérateur Secondaire",
            min_temp=2.0,
            max_temp=8.0,
        )
        sensor2 = Sensor.objects.create(
            refrigerator=frigo2,
            device_uid="esp8266-002",
        )

        response = self.client.post(
            "/post/",
            {"temperature": 4.0, "humidity": 45.0, "device_uid": "esp8266-002"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            set(response.data.keys()),
            {"id", "temperature", "humidity", "date"},
        )

        measurement = Measurement.objects.get(pk=response.data["id"])
        sensor2.refresh_from_db()
        self.assertEqual(measurement.sensor_id, sensor2.id)
        self.assertEqual(measurement.refrigerator_id, frigo2.id)
        self.assertEqual(sensor2.last_seen_at, measurement.recorded_at)

    def test_post_with_unknown_device_uid_returns_404(self):
        response = self.client.post(
            "/post/",
            {"temperature": 5.0, "humidity": 50.0, "device_uid": "unknown-sensor"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(Measurement.objects.count(), 0)

    def test_post_with_inactive_device_uid_returns_400(self):
        frigo = Refrigerator.objects.get(code="FRIGO-01")
        Sensor.objects.create(
            refrigerator=frigo,
            device_uid="esp8266-off",
            is_active=False,
        )

        response = self.client.post(
            "/post/",
            {"temperature": 5.0, "humidity": 50.0, "device_uid": "esp8266-off"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Measurement.objects.count(), 0)

    def test_get_list_returns_200_and_historical_json_format(self):
        frigo = Refrigerator.objects.get(code="FRIGO-01")
        sensor = Sensor.objects.get(device_uid="esp8266-001")
        Dht11.objects.create(
            refrigerator=frigo,
            sensor=sensor,
            temperature=24.5,
            humidity=54.0,
        )

        response = self.client.get("/list/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("data", response.data)
        self.assertEqual(len(response.data["data"]), 1)
        item = response.data["data"][0]
        self.assertEqual(set(item.keys()), {"id", "temperature", "humidity", "date"})
        self.assertEqual(item["temperature"], 24.5)
        self.assertEqual(item["humidity"], 54.0)


@override_settings(**TEST_SETTINGS)
class IncidentManagementTests(APITestCase):
    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_normal_temperatures_create_no_incident(self, mock_send_mail, mock_telebot):
        for temp in (2.0, 5.0, 8.0):
            response = self.client.post(
                "/post/",
                {"temperature": temp, "humidity": 50.0},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        self.assertEqual(Measurement.objects.count(), 3)
        self.assertEqual(Incident.objects.count(), 0)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_first_low_temp_anomaly_creates_low_temp_incident(
        self, mock_send_mail, mock_telebot
    ):
        response = self.client.post(
            "/post/",
            {"temperature": 1.5, "humidity": 50.0},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Incident.objects.count(), 1)
        incident = Incident.objects.get()
        self.assertEqual(incident.status, Incident.Status.OPEN)
        self.assertEqual(incident.severity, Incident.Severity.LOW_TEMP)
        self.assertEqual(incident.trigger_temp, 1.5)
        self.assertEqual(incident.min_temp_observed, 1.5)
        self.assertEqual(incident.max_temp_observed, 1.5)
        self.assertEqual(incident.out_of_range_count, 1)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_first_high_temp_anomaly_creates_high_temp_incident(
        self, mock_send_mail, mock_telebot
    ):
        response = self.client.post(
            "/post/",
            {"temperature": 9.5, "humidity": 50.0},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Incident.objects.count(), 1)
        incident = Incident.objects.get()
        self.assertEqual(incident.status, Incident.Status.OPEN)
        self.assertEqual(incident.severity, Incident.Severity.HIGH_TEMP)
        self.assertEqual(incident.trigger_temp, 9.5)
        self.assertEqual(incident.min_temp_observed, 9.5)
        self.assertEqual(incident.max_temp_observed, 9.5)
        self.assertEqual(incident.out_of_range_count, 1)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_consecutive_anomalies_update_single_open_incident(
        self, mock_send_mail, mock_telebot
    ):
        for temp in (10.0, 12.5, 9.0):
            response = self.client.post(
                "/post/",
                {"temperature": temp, "humidity": 52.0},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        self.assertEqual(Incident.objects.count(), 1)
        incident = Incident.objects.get()
        self.assertEqual(incident.status, Incident.Status.OPEN)
        self.assertEqual(incident.severity, Incident.Severity.HIGH_TEMP)
        self.assertEqual(incident.trigger_temp, 10.0)
        self.assertEqual(incident.min_temp_observed, 9.0)
        self.assertEqual(incident.max_temp_observed, 12.5)
        self.assertEqual(incident.out_of_range_count, 3)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_switch_low_temp_to_high_temp_keeps_single_incident_and_updates_severity(
        self, mock_send_mail, mock_telebot
    ):
        self.client.post("/post/", {"temperature": 0.5, "humidity": 50.0}, format="json")
        self.client.post("/post/", {"temperature": 11.0, "humidity": 50.0}, format="json")

        self.assertEqual(Incident.objects.count(), 1)
        incident = Incident.objects.get()
        self.assertEqual(incident.status, Incident.Status.OPEN)
        self.assertEqual(incident.severity, Incident.Severity.HIGH_TEMP)
        self.assertEqual(incident.trigger_temp, 0.5)
        self.assertEqual(incident.min_temp_observed, 0.5)
        self.assertEqual(incident.max_temp_observed, 11.0)
        self.assertEqual(incident.out_of_range_count, 2)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_return_to_normal_closes_open_incident(self, mock_send_mail, mock_telebot):
        self.client.post("/post/", {"temperature": 10.0, "humidity": 50.0}, format="json")
        response = self.client.post(
            "/post/",
            {"temperature": 5.0, "humidity": 50.0},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        incident = Incident.objects.get()
        self.assertEqual(incident.status, Incident.Status.CLOSED)
        self.assertIsNotNone(incident.closed_at)
        self.assertGreaterEqual(incident.closed_at, incident.opened_at)
        self.assertIsNotNone(incident.duration_seconds)
        self.assertGreaterEqual(incident.duration_seconds, 0)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_ack_does_not_close_incident(self, mock_send_mail, mock_telebot):
        user = User.objects.create_user(username="tech1", password="secret")
        self.client.post("/post/", {"temperature": 9.5, "humidity": 50.0}, format="json")
        incident = Incident.objects.get()

        Acknowledgment.objects.create(
            incident=incident,
            user=user,
            role_at_ack="TECHNICIAN",
            note="Vérification en cours",
        )
        Incident.objects.filter(pk=incident.pk).update(is_acknowledged=True)

        self.client.post("/post/", {"temperature": 10.5, "humidity": 50.0}, format="json")
        incident.refresh_from_db()
        self.assertEqual(incident.status, Incident.Status.OPEN)
        self.assertTrue(incident.is_acknowledged)
        self.assertEqual(incident.out_of_range_count, 2)

        self.client.post("/post/", {"temperature": 4.5, "humidity": 50.0}, format="json")
        incident.refresh_from_db()
        self.assertEqual(incident.status, Incident.Status.CLOSED)
        self.assertTrue(incident.is_acknowledged)
        self.assertEqual(incident.acknowledgments.count(), 1)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_new_anomaly_after_close_creates_second_incident(
        self, mock_send_mail, mock_telebot
    ):
        self.client.post("/post/", {"temperature": 10.0, "humidity": 50.0}, format="json")
        self.client.post("/post/", {"temperature": 5.0, "humidity": 50.0}, format="json")
        self.client.post("/post/", {"temperature": 1.0, "humidity": 50.0}, format="json")

        self.assertEqual(Incident.objects.count(), 2)
        first = Incident.objects.order_by("id").first()
        second = Incident.objects.order_by("id").last()
        self.assertEqual(first.status, Incident.Status.CLOSED)
        self.assertEqual(second.status, Incident.Status.OPEN)
        self.assertEqual(second.severity, Incident.Severity.LOW_TEMP)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_multiple_refrigerators_are_isolated(self, mock_send_mail, mock_telebot):
        frigo2 = Refrigerator.objects.create(
            code="FRIGO-02",
            name="Réfrigérateur 2",
            min_temp=2.0,
            max_temp=8.0,
        )
        Sensor.objects.create(refrigerator=frigo2, device_uid="esp8266-002")

        self.client.post("/post/", {"temperature": 10.0, "humidity": 50.0}, format="json")
        self.client.post(
            "/post/",
            {"temperature": 5.0, "humidity": 50.0, "device_uid": "esp8266-002"},
            format="json",
        )
        self.assertEqual(Incident.objects.filter(refrigerator__code="FRIGO-01").count(), 1)
        self.assertEqual(Incident.objects.filter(refrigerator__code="FRIGO-02").count(), 0)

        self.client.post(
            "/post/",
            {"temperature": 0.5, "humidity": 50.0, "device_uid": "esp8266-002"},
            format="json",
        )
        self.assertEqual(
            Incident.objects.filter(
                refrigerator__code="FRIGO-01", status=Incident.Status.OPEN
            ).count(),
            1,
        )
        self.assertEqual(
            Incident.objects.filter(
                refrigerator__code="FRIGO-02", status=Incident.Status.OPEN
            ).count(),
            1,
        )

    def test_concurrency_integrity_error_recovers_and_updates_open_incident(self):
        frigo = Refrigerator.objects.get(code="FRIGO-01")
        sensor = Sensor.objects.get(device_uid="esp8266-001")
        measurement = Measurement.objects.create(
            refrigerator=frigo,
            sensor=sensor,
            temperature=11.5,
            humidity=50.0,
        )

        from . import services as dht_services

        real_update = dht_services._update_open_incident
        calls = {"count": 0}

        def concurrent_update(ref, temp, sev):
            calls["count"] += 1
            if calls["count"] == 1:
                Incident.objects.create(
                    refrigerator=frigo,
                    status=Incident.Status.OPEN,
                    severity=Incident.Severity.HIGH_TEMP,
                    trigger_temp=9.2,
                    min_temp_observed=9.2,
                    max_temp_observed=9.2,
                    out_of_range_count=1,
                )
                return 0
            return real_update(ref, temp, sev)

        with patch("DHT.services._update_open_incident", side_effect=concurrent_update):
            incident = process_measurement_incident(measurement)

        self.assertEqual(calls["count"], 2)
        self.assertIsNotNone(incident)
        self.assertEqual(
            Incident.objects.filter(refrigerator=frigo, status=Incident.Status.OPEN).count(),
            1,
        )
        self.assertEqual(incident.trigger_temp, 9.2)
        self.assertEqual(incident.min_temp_observed, 9.2)
        self.assertEqual(incident.max_temp_observed, 11.5)
        self.assertEqual(incident.out_of_range_count, 2)

    def test_inactive_refrigerator_rejects_post_with_400(self):
        frigo = Refrigerator.objects.get(code="FRIGO-01")
        frigo.is_active = False
        frigo.save(update_fields=["is_active"])

        response = self.client.post(
            "/post/",
            {"temperature": 5.0, "humidity": 50.0},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Measurement.objects.count(), 0)
        self.assertEqual(Incident.objects.count(), 0)


@override_settings(**TEST_SETTINGS)
class DashboardReadAPITests(APITestCase):
    def setUp(self):
        self.frigo1 = Refrigerator.objects.get(code="FRIGO-01")
        self.sensor1 = Sensor.objects.get(device_uid="esp8266-001")
        self.frigo2 = Refrigerator.objects.create(
            code="FRIGO-02",
            name="Réfrigérateur Secondaire",
            location="Salle B",
            min_temp=2.0,
            max_temp=8.0,
        )
        self.sensor2 = Sensor.objects.create(
            refrigerator=self.frigo2,
            device_uid="esp8266-002",
        )

    def test_dashboard_without_measurements_returns_empty_state(self):
        response = self.client.get("/api/dashboard/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["refrigerator"]["code"], "FRIGO-01")
        self.assertEqual(len(response.data["refrigerators"]), 2)
        self.assertIsNone(response.data["latest_measurement"])
        self.assertEqual(response.data["status"], "NO_DATA")
        self.assertIsNone(response.data["open_incident"])
        self.assertIsNone(response.data["prediction_15m"])
        self.assertEqual(response.data["chart"]["timestamps"], [])
        self.assertEqual(response.data["recent_measurements"], [])

    def test_dashboard_without_any_refrigerator_returns_clean_payload(self):
        Sensor.objects.all().delete()
        Refrigerator.objects.all().delete()

        response = self.client.get("/api/dashboard/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["refrigerator"])
        self.assertEqual(response.data["refrigerators"], [])
        self.assertIsNone(response.data["latest_measurement"])
        self.assertEqual(response.data["status"], "NO_DATA")
        self.assertIsNone(response.data["open_incident"])
        self.assertIsNone(response.data["prediction_15m"])

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_dashboard_returns_latest_measurement_and_open_incident_with_range_isolation(
        self, mock_send_mail, mock_telebot
    ):
        old_m = Measurement.objects.create(
            refrigerator=self.frigo1,
            sensor=self.sensor1,
            temperature=9.8,
            humidity=60.0,
        )
        old_time = timezone.now() - timedelta(days=5)
        Measurement.objects.filter(pk=old_m.pk).update(recorded_at=old_time)

        inc = Incident.objects.create(
            refrigerator=self.frigo1,
            status=Incident.Status.OPEN,
            severity=Incident.Severity.HIGH_TEMP,
            trigger_temp=9.8,
            min_temp_observed=9.8,
            max_temp_observed=11.2,
            out_of_range_count=2,
        )
        Incident.objects.filter(pk=inc.pk).update(
            opened_at=timezone.now() - timedelta(minutes=15)
        )

        # Avec ?range=1h, la carte KPI doit toujours afficher la dernière mesure âgée de 5 jours
        response = self.client.get("/api/dashboard/?refrigerator=FRIGO-01&range=1h")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "ALERT")
        self.assertIsNotNone(response.data["latest_measurement"])
        self.assertEqual(response.data["latest_measurement"]["temperature"], 9.8)
        self.assertEqual(response.data["latest_measurement"]["humidity"], 60.0)
        self.assertFalse(response.data["latest_measurement"]["in_range"])

        open_inc = response.data["open_incident"]
        self.assertIsNotNone(open_inc)
        self.assertEqual(open_inc["id"], inc.id)
        self.assertEqual(open_inc["min_temp_observed"], 9.8)
        self.assertEqual(open_inc["max_temp_observed"], 11.2)
        self.assertGreaterEqual(open_inc["duration_seconds"], 890)
        self.assertEqual(response.data["chart"]["timestamps"], [])
        self.assertIsNone(response.data["prediction_15m"])

    def test_measurements_filtering_by_refrigerator_period_and_all(self):
        m1 = Measurement.objects.create(
            refrigerator=self.frigo1, sensor=self.sensor1, temperature=4.5, humidity=50.0
        )
        m2 = Measurement.objects.create(
            refrigerator=self.frigo1, sensor=self.sensor1, temperature=5.2, humidity=51.0
        )
        Measurement.objects.create(
            refrigerator=self.frigo2, sensor=self.sensor2, temperature=6.1, humidity=52.0
        )

        # Vieillir m1 de 10 jours
        Measurement.objects.filter(pk=m1.pk).update(
            recorded_at=timezone.now() - timedelta(days=10)
        )

        # Filtre réfrigérateur + range=all
        resp_all = self.client.get("/api/measurements/?refrigerator=FRIGO-01&range=all")
        self.assertEqual(resp_all.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_all.data["count"], 2)
        self.assertEqual(resp_all.data["chart"]["temperatures"], [4.5, 5.2])
        self.assertEqual(resp_all.data["chart"]["min_temp"], 2.0)
        self.assertEqual(resp_all.data["chart"]["max_temp"], 8.0)

        # Filtre range=24h : ne garde que m2
        resp_24h = self.client.get("/api/measurements/?refrigerator=FRIGO-01&range=24h")
        self.assertEqual(resp_24h.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_24h.data["count"], 1)
        self.assertEqual(resp_24h.data["results"][0]["id"], m2.id)

        # Filtre range=all sans réfrigérateur : retourne les 3 mesures
        resp_global = self.client.get("/api/measurements/?range=all")
        self.assertEqual(resp_global.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_global.data["count"], 3)

        # Filtre start/end explicite
        start_iso = (timezone.now() - timedelta(days=12)).date().isoformat()
        end_iso = (timezone.now() - timedelta(days=8)).date().isoformat()
        resp_dates = self.client.get(
            f"/api/measurements/?refrigerator=FRIGO-01&start={start_iso}&end={end_iso}"
        )
        self.assertEqual(resp_dates.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_dates.data["count"], 1)
        self.assertEqual(resp_dates.data["results"][0]["id"], m1.id)

    def test_measurements_export_csv_format_and_filters(self):
        m1 = Measurement.objects.create(
            refrigerator=self.frigo1, sensor=self.sensor1, temperature=3.8, humidity=47.0
        )
        Measurement.objects.create(
            refrigerator=self.frigo2, sensor=self.sensor2, temperature=7.1, humidity=49.0
        )
        Measurement.objects.filter(pk=m1.pk).update(
            recorded_at=timezone.now() - timedelta(days=3)
        )

        # Export filtré sur FRIGO-01 et range=all
        resp = self.client.get("/api/measurements/export/csv/?refrigerator=FRIGO-01&range=all")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIn("text/csv", resp["Content-Type"])
        self.assertIn("measurements_FRIGO-01.csv", resp["Content-Disposition"])

        content = resp.content.decode("utf-8-sig")
        rows = list(csv.reader(StringIO(content)))
        self.assertEqual(
            rows[0],
            [
                "id",
                "refrigerator_code",
                "refrigerator_name",
                "sensor_uid",
                "temperature",
                "humidity",
                "recorded_at",
            ],
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][1], "FRIGO-01")
        self.assertEqual(rows[1][3], "esp8266-001")
        self.assertEqual(rows[1][4], "3.8")
        self.assertEqual(rows[1][5], "47.0")

        # Export filtré sur 1h (aucune mesure pour FRIGO-01) -> en-tête seul
        resp_empty = self.client.get("/api/measurements/export/csv/?refrigerator=FRIGO-01&range=1h")
        self.assertEqual(resp_empty.status_code, status.HTTP_200_OK)
        empty_rows = list(csv.reader(StringIO(resp_empty.content.decode("utf-8-sig"))))
        self.assertEqual(len(empty_rows), 1)

    def test_invalid_query_parameters_return_400(self):
        for url in (
            "/api/dashboard/?refrigerator=UNKNOWN",
            "/api/dashboard/?range=invalid",
            "/api/dashboard/?limit=-5",
            "/api/measurements/?range=999h",
            "/api/measurements/?start=not-a-date",
            "/api/measurements/?start=2026-12-10&end=2026-12-01",
            "/api/measurements/?order=random",
            "/api/measurements/?limit=abc",
            "/api/measurements/export/csv/?range=bad",
            "/api/measurements/export/csv/?refrigerator=UNKNOWN",
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, msg=url)


@override_settings(**TEST_SETTINGS)
class OperatorActionsAndAuthTests(APITestCase):
    def setUp(self):
        self.frigo = Refrigerator.objects.get(code="FRIGO-01")
        self.tech_group, _ = Group.objects.get_or_create(name=RoleChoices.TECHNICIAN)
        self.manager_group, _ = Group.objects.get_or_create(name=RoleChoices.MANAGER)

        self.tech_user = User.objects.create_user(
            username="tech_op",
            email="tech_op@example.com",
            password="tech-password-123",
        )
        self.tech_group.user_set.add(self.tech_user)

        self.manager_user = User.objects.create_user(
            username="manager_op",
            email="manager_op@example.com",
            password="manager-password-123",
        )
        self.manager_group.user_set.add(self.manager_user)

    def _create_open_incident(self):
        return Incident.objects.create(
            refrigerator=self.frigo,
            status=Incident.Status.OPEN,
            severity=Incident.Severity.HIGH_TEMP,
            trigger_temp=10.5,
            min_temp_observed=10.5,
            max_temp_observed=10.5,
            out_of_range_count=1,
        )

    def _create_closed_incident(self):
        opened_at = timezone.now() - timedelta(minutes=30)
        closed_at = timezone.now()
        inc = Incident.objects.create(
            refrigerator=self.frigo,
            status=Incident.Status.OPEN,
            severity=Incident.Severity.HIGH_TEMP,
            trigger_temp=10.5,
            min_temp_observed=10.5,
            max_temp_observed=11.0,
            out_of_range_count=2,
        )
        Incident.objects.filter(pk=inc.pk).update(
            opened_at=opened_at,
            status=Incident.Status.CLOSED,
            closed_at=closed_at,
            duration_seconds=1800,
        )
        inc.refresh_from_db()
        return inc

    def test_login_valid_invalid_and_logout(self):
        # Connexion invalide
        bad_resp = self.client.post(
            "/api/auth/login/",
            {"username": "tech_op", "password": "wrong-password"},
            format="json",
        )
        self.assertEqual(bad_resp.status_code, status.HTTP_401_UNAUTHORIZED)

        me_anon = self.client.get("/api/auth/me/")
        self.assertFalse(me_anon.data["authenticated"])

        # Connexion valide
        ok_resp = self.client.post(
            "/api/auth/login/",
            {"username": "tech_op", "password": "tech-password-123"},
            format="json",
        )
        self.assertEqual(ok_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(ok_resp.data["authenticated"])
        self.assertEqual(ok_resp.data["username"], "tech_op")
        self.assertEqual(ok_resp.data["role"], RoleChoices.TECHNICIAN)

        me_auth = self.client.get("/api/auth/me/")
        self.assertTrue(me_auth.data["authenticated"])
        self.assertEqual(me_auth.data["username"], "tech_op")

        # Déconnexion
        logout_resp = self.client.post("/api/auth/logout/")
        self.assertEqual(logout_resp.status_code, status.HTTP_200_OK)
        self.assertFalse(logout_resp.data["authenticated"])

        me_after = self.client.get("/api/auth/me/")
        self.assertFalse(me_after.data["authenticated"])

    def test_anonymous_access_is_rejected_on_all_operator_actions(self):
        inc = self._create_open_incident()
        for url, payload in (
            (f"/api/incidents/{inc.id}/ack/", {"note": "test"}),
            (f"/api/incidents/{inc.id}/comment/", {"content": "test"}),
            (f"/api/incidents/{inc.id}/archive/", {}),
        ):
            resp = self.client.post(url, payload, format="json")
            self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN, msg=url)

    def test_ack_open_incident_multiple_acks_and_refuse_closed_incident(self):
        inc = self._create_open_incident()

        # Premier ACK par le technicien via session login
        self.client.post(
            "/api/auth/login/",
            {"username": "tech_op", "password": "tech-password-123"},
            format="json",
        )
        ack1 = self.client.post(
            f"/api/incidents/{inc.id}/ack/",
            {"note": "Intervention démarrée"},
            format="json",
        )
        self.assertEqual(ack1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(ack1.data["username"], "tech_op")
        self.assertEqual(ack1.data["role_at_ack"], RoleChoices.TECHNICIAN)
        self.assertEqual(ack1.data["note"], "Intervention démarrée")
        self.assertIsNotNone(ack1.data["acknowledged_at"])
        self.assertTrue(ack1.data["is_acknowledged"])
        self.assertEqual(ack1.data["incident_status"], Incident.Status.OPEN)

        # Deuxième ACK par le manager sur le même incident OPEN
        self.client.post("/api/auth/logout/")
        self.client.post(
            "/api/auth/login/",
            {"username": "manager_op", "password": "manager-password-123"},
            format="json",
        )
        ack2 = self.client.post(
            f"/api/incidents/{inc.id}/ack/",
            {"note": "Suivi manager"},
            format="json",
        )
        self.assertEqual(ack2.status_code, status.HTTP_201_CREATED)
        self.assertEqual(ack2.data["username"], "manager_op")
        self.assertEqual(ack2.data["role_at_ack"], RoleChoices.MANAGER)

        inc.refresh_from_db()
        self.assertEqual(inc.status, Incident.Status.OPEN)
        self.assertTrue(inc.is_acknowledged)
        self.assertEqual(inc.acknowledgments.count(), 2)

        # Refus ACK sur un incident fermé
        closed_at = timezone.now()
        Incident.objects.filter(pk=inc.pk).update(
            status=Incident.Status.CLOSED,
            closed_at=closed_at,
            duration_seconds=10,
        )
        ack_closed = self.client.post(
            f"/api/incidents/{inc.id}/ack/",
            {"note": "Trop tard"},
            format="json",
        )
        self.assertEqual(ack_closed.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(inc.acknowledgments.count(), 2)

    def test_comment_creation_and_history_traceability(self):
        inc = self._create_open_incident()
        self.client.login(username="tech_op", password="tech-password-123")

        empty_resp = self.client.post(
            f"/api/incidents/{inc.id}/comment/",
            {"content": "   "},
            format="json",
        )
        self.assertEqual(empty_resp.status_code, status.HTTP_400_BAD_REQUEST)

        c1 = self.client.post(
            f"/api/incidents/{inc.id}/comment/",
            {"content": "Porte entrouverte constatée"},
            format="json",
        )
        self.assertEqual(c1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(c1.data["username"], "tech_op")
        self.assertEqual(c1.data["content"], "Porte entrouverte constatée")
        self.assertIsNotNone(c1.data["created_at"])

        self.client.login(username="manager_op", password="manager-password-123")
        c2 = self.client.post(
            f"/api/incidents/{inc.id}/comment/",
            {"content": "Joint de porte à remplacer"},
            format="json",
        )
        self.assertEqual(c2.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Comment.objects.filter(incident=inc).count(), 2)

    def test_archive_refuses_open_and_archives_closed_incident_preserving_history(self):
        open_inc = self._create_open_incident()
        self.client.login(username="manager_op", password="manager-password-123")

        # Refus sur incident OPEN
        refuse_resp = self.client.post(f"/api/incidents/{open_inc.id}/archive/")
        self.assertEqual(refuse_resp.status_code, status.HTTP_400_BAD_REQUEST)
        open_inc.refresh_from_db()
        self.assertEqual(open_inc.status, Incident.Status.OPEN)
        self.assertIsNone(open_inc.archived_at)

        # Clôture puis ajout ACK + Commentaire historiques
        Acknowledgment.objects.create(
            incident=open_inc,
            user=self.tech_user,
            role_at_ack=RoleChoices.TECHNICIAN,
            note="ACK historique",
        )
        Comment.objects.create(
            incident=open_inc,
            user=self.tech_user,
            content="Commentaire historique",
        )
        closed_at = timezone.now()
        Incident.objects.filter(pk=open_inc.pk).update(
            status=Incident.Status.CLOSED,
            is_acknowledged=True,
            closed_at=closed_at,
            duration_seconds=120,
        )

        # Archivage autorisé sur incident CLOSED
        arch_resp = self.client.post(f"/api/incidents/{open_inc.id}/archive/")
        self.assertEqual(arch_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(arch_resp.data["status"], Incident.Status.ARCHIVED)
        self.assertEqual(arch_resp.data["archived_by_username"], "manager_op")
        self.assertIsNotNone(arch_resp.data["archived_at"])
        self.assertEqual(arch_resp.data["duration_seconds"], 120)

        open_inc.refresh_from_db()
        self.assertEqual(open_inc.archived_by_id, self.manager_user.id)
        self.assertEqual(open_inc.acknowledgments.count(), 1)
        self.assertEqual(open_inc.comments.count(), 1)

        # Refus d'archiver une seconde fois un incident déjà ARCHIVED
        re_arch = self.client.post(f"/api/incidents/{open_inc.id}/archive/")
        self.assertEqual(re_arch.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_ack_via_api_does_not_stop_notification_escalation(
        self, mock_send_mail, mock_telebot
    ):
        # Ouverture de l'incident via /post/ (alerte N1 TECHNICIAN)
        self.client.post("/post/", {"temperature": 10.0, "humidity": 50.0}, format="json")
        inc = Incident.objects.get()

        # ACK via /api/incidents/<id>/ack/
        self.client.login(username="tech_op", password="tech-password-123")
        ack_resp = self.client.post(
            f"/api/incidents/{inc.id}/ack/",
            {"note": "Vu par technicien"},
            format="json",
        )
        self.assertEqual(ack_resp.status_code, status.HTTP_201_CREATED)

        # L'escalade à +1h et +2h continue normalement
        process_incident_escalations(inc, now=inc.opened_at + timedelta(hours=2, minutes=5))
        inc.refresh_from_db()
        self.assertEqual(inc.status, Incident.Status.OPEN)
        self.assertTrue(inc.is_acknowledged)
        self.assertEqual(inc.escalation_level, 3)
        self.assertEqual(
            Notification.objects.filter(
                incident=inc,
                notification_type=Notification.NotificationType.ALERT,
                delivery_status=Notification.DeliveryStatus.SENT,
            ).count(),
            6,
        )


@override_settings(**TEST_SETTINGS)
class DashboardFrontendAndSecurityTests(APITestCase):
    def setUp(self):
        self.frigo = Refrigerator.objects.get(code="FRIGO-01")
        self.tech_group, _ = Group.objects.get_or_create(name=RoleChoices.TECHNICIAN)
        self.user = User.objects.create_user(
            username="dash_tech",
            email="dash_tech@example.com",
            password="dash-password-123",
        )
        self.tech_group.user_set.add(self.user)

    def test_login_page_is_first_page_and_dashboard_requires_authentication(self):
        for url in ("/", "/suivi/", "/dashboard/", "/archivage/"):
            anon_resp = self.client.get(url)
            self.assertEqual(anon_resp.status_code, status.HTTP_302_FOUND)
            self.assertTrue(anon_resp["Location"].startswith("/login/"))

        login_get = self.client.get("/login/")
        self.assertEqual(login_get.status_code, status.HTTP_200_OK)
        self.assertIn("csrftoken", login_get.cookies)
        login_html = login_get.content.decode("utf-8")
        self.assertIn("ThermoCare Lab", login_html)
        self.assertIn("Connexion opérateur", login_html)
        self.assertIn("dashboard.css", login_html)

        bad_login = self.client.post(
            "/login/",
            {"username": "dash_tech", "password": "wrong-password"},
        )
        self.assertEqual(bad_login.status_code, status.HTTP_200_OK)
        self.assertIn(
            "Identifiant ou mot de passe invalide.",
            bad_login.content.decode("utf-8"),
        )

        ok_login = self.client.post(
            "/login/",
            {"username": "dash_tech", "password": "dash-password-123"},
        )
        self.assertEqual(ok_login.status_code, status.HTTP_302_FOUND)
        self.assertEqual(ok_login["Location"], "/")

        for url in ("/", "/suivi/", "/dashboard/"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertIn("csrftoken", response.cookies)
            html = response.content.decode("utf-8")
            self.assertIn("ThermoCare Lab", html)
            self.assertIn("echarts.min.js", html)
            self.assertIn("dashboard.js", html)
            self.assertIn("dashboard.css", html)
            self.assertNotIn("login-modal", html)

        arch_resp = self.client.get("/archivage/")
        self.assertEqual(arch_resp.status_code, status.HTTP_200_OK)
        self.assertIn("archivage.js", arch_resp.content.decode("utf-8"))

    def test_admin_login_redirects_directly_to_admin(self):
        User.objects.create_superuser(
            username="admin_redirect_test",
            email="admin_redirect@example.com",
            password="admin-password-123",
        )
        admin_login = self.client.post(
            "/login/",
            {"username": "admin_redirect_test", "password": "admin-password-123"},
        )
        self.assertEqual(admin_login.status_code, status.HTTP_302_FOUND)
        self.assertEqual(admin_login["Location"], "/admin/")

        already_logged = self.client.get("/login/")
        self.assertEqual(already_logged.status_code, status.HTTP_302_FOUND)
        self.assertEqual(already_logged["Location"], "/admin/")

        admin_logout = self.client.post("/admin/logout/")
        self.assertEqual(admin_logout.status_code, status.HTTP_302_FOUND)
        self.assertEqual(admin_logout["Location"], "/login/")

    def test_incidents_list_endpoint_returns_acks_and_comments_and_filters(self):
        inc = Incident.objects.create(
            refrigerator=self.frigo,
            status=Incident.Status.OPEN,
            severity=Incident.Severity.HIGH_TEMP,
            trigger_temp=10.0,
            min_temp_observed=10.0,
            max_temp_observed=10.0,
        )
        Acknowledgment.objects.create(
            incident=inc,
            user=self.user,
            role_at_ack=RoleChoices.TECHNICIAN,
            note="Prise en charge UI",
        )
        Comment.objects.create(
            incident=inc,
            user=self.user,
            content="Commentaire UI",
        )

        resp_all = self.client.get("/api/incidents/?refrigerator=FRIGO-01")
        self.assertEqual(resp_all.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_all.data["count"], 1)
        row = resp_all.data["results"][0]
        self.assertEqual(row["id"], inc.id)
        self.assertEqual(len(row["acknowledgments"]), 1)
        self.assertEqual(row["acknowledgments"][0]["note"], "Prise en charge UI")
        self.assertEqual(len(row["comments"]), 1)
        self.assertEqual(row["comments"][0]["content"], "Commentaire UI")

        resp_closed = self.client.get("/api/incidents/?status=CLOSED")
        self.assertEqual(resp_closed.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_closed.data["count"], 0)

        resp_bad = self.client.get("/api/incidents/?status=INVALID")
        self.assertEqual(resp_bad.status_code, status.HTTP_400_BAD_REQUEST)

    def test_csrf_protection_enforced_on_operator_actions(self):
        inc = Incident.objects.create(
            refrigerator=self.frigo,
            status=Incident.Status.OPEN,
            severity=Incident.Severity.HIGH_TEMP,
            trigger_temp=10.0,
            min_temp_observed=10.0,
            max_temp_observed=10.0,
        )

        csrf_client = APIClient(enforce_csrf_checks=True)
        get_resp = csrf_client.get("/login/")
        csrf_token = get_resp.cookies["csrftoken"].value

        # Connexion avec CSRF valide
        login_resp = csrf_client.post(
            "/api/auth/login/",
            {"username": "dash_tech", "password": "dash-password-123"},
            format="json",
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(login_resp.status_code, status.HTTP_200_OK)
        csrf_token_after_login = login_resp.cookies.get("csrftoken")
        if csrf_token_after_login:
            csrf_token = csrf_token_after_login.value

        # POST sans X-CSRFToken -> 403 Forbidden
        no_csrf = csrf_client.post(
            f"/api/incidents/{inc.id}/ack/",
            {"note": "Sans CSRF"},
            format="json",
        )
        self.assertEqual(no_csrf.status_code, status.HTTP_403_FORBIDDEN)

        # POST avec X-CSRFToken valide -> 201 Created
        with_csrf = csrf_client.post(
            f"/api/incidents/{inc.id}/ack/",
            {"note": "Avec CSRF"},
            format="json",
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(with_csrf.status_code, status.HTTP_201_CREATED)


@override_settings(**TEST_SETTINGS)
class PredictionC1IntegrationTests(APITestCase):
    def setUp(self):
        clear_c1_model_cache()
        self.frigo = Refrigerator.objects.get(code="FRIGO-01")
        self.sensor = Sensor.objects.get(device_uid="esp8266-001")

    def tearDown(self):
        clear_c1_model_cache()

    def _create_pair(
        self,
        delta,
        *,
        prev_temp=4.5,
        prev_hum=50.0,
        curr_temp=4.8,
        curr_hum=51.0,
        curr_time=None,
    ):
        base_time = curr_time or timezone.now().replace(microsecond=0)
        prev_m = Measurement.objects.create(
            refrigerator=self.frigo,
            sensor=self.sensor,
            temperature=prev_temp,
            humidity=prev_hum,
        )
        curr_m = Measurement.objects.create(
            refrigerator=self.frigo,
            sensor=self.sensor,
            temperature=curr_temp,
            humidity=curr_hum,
        )
        Measurement.objects.filter(pk=prev_m.pk).update(recorded_at=base_time - delta)
        Measurement.objects.filter(pk=curr_m.pk).update(recorded_at=base_time)
        prev_m.refresh_from_db()
        curr_m.refresh_from_db()
        return prev_m, curr_m

    def test_nominal_interval_setting_is_20_minutes(self):
        self.assertEqual(django_settings.MEASUREMENT_INTERVAL_MINUTES, 20)

    def test_prediction_succeeds_for_all_four_trained_frequencies(self):
        import pandas as pd

        artifact = load_c1_artifact()
        self.assertIsNotNone(artifact)
        fixed_curr = timezone.now().replace(microsecond=0)

        for freq_minutes in (1, 5, 10, 20):
            with self.subTest(freq_minutes=freq_minutes):
                Measurement.objects.filter(refrigerator=self.frigo).delete()
                prev_m, curr_m = self._create_pair(
                    timedelta(minutes=freq_minutes),
                    curr_time=fixed_curr,
                )

                vec = compute_c1_features_from_pair(
                    prev_m.recorded_at,
                    prev_m.temperature,
                    prev_m.humidity,
                    curr_m.recorded_at,
                    curr_m.temperature,
                    curr_m.humidity,
                )
                expected = float(
                    artifact["model"].predict(
                        pd.DataFrame([vec], columns=FEATURE_NAMES)
                    )[0]
                )

                pred = predict_temperature_15m(self.frigo)
                self.assertIsInstance(pred, float)
                self.assertAlmostEqual(pred, expected, places=10)

                resp = self.client.get("/api/dashboard/?refrigerator=FRIGO-01")
                self.assertEqual(resp.status_code, status.HTTP_200_OK)
                self.assertAlmostEqual(resp.data["prediction_15m"], expected, places=10)

    def test_dashboard_prediction_is_independent_of_chart_range_filter(self):
        curr_time = timezone.now().replace(microsecond=0) - timedelta(minutes=50)
        self._create_pair(timedelta(minutes=20), curr_time=curr_time)

        # La mesure précédente (t - 70 min) est hors ?range=1h, mais la prédiction doit rester disponible
        resp = self.client.get("/api/dashboard/?refrigerator=FRIGO-01&range=1h")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(resp.data["chart"]["timestamps"]), 1)
        self.assertIsInstance(resp.data["prediction_15m"], float)

    def test_unsupported_intervals_return_none_without_extrapolation(self):
        for delta in (
            timedelta(seconds=30),
            timedelta(minutes=7),
            timedelta(minutes=15),
            timedelta(minutes=20, seconds=15),
            timedelta(minutes=45),
        ):
            with self.subTest(delta=delta):
                Measurement.objects.filter(refrigerator=self.frigo).delete()
                self._create_pair(delta)
                self.assertIsNone(predict_temperature_15m(self.frigo))

                resp = self.client.get("/api/dashboard/?refrigerator=FRIGO-01")
                self.assertEqual(resp.status_code, status.HTTP_200_OK)
                self.assertIsNone(resp.data["prediction_15m"])
                self.assertIsNotNone(resp.data["latest_measurement"])

    def test_fewer_than_two_measurements_returns_none(self):
        self.assertIsNone(predict_temperature_15m(self.frigo))

        Measurement.objects.create(
            refrigerator=self.frigo,
            sensor=self.sensor,
            temperature=5.0,
            humidity=50.0,
        )
        self.assertIsNone(predict_temperature_15m(self.frigo))

        resp = self.client.get("/api/dashboard/?refrigerator=FRIGO-01")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIsNone(resp.data["prediction_15m"])

    def test_identical_or_reversed_timestamps_return_none(self):
        curr_time = timezone.now().replace(microsecond=0)
        # Dates strictement identiques (dt = 0)
        self._create_pair(timedelta(seconds=0), curr_time=curr_time)
        self.assertIsNone(predict_temperature_15m(self.frigo))

        # Cas défensif : dates inversées simulées directement sur le jeu retourné
        m_newer = Measurement(
            id=1,
            refrigerator=self.frigo,
            sensor=self.sensor,
            temperature=4.8,
            humidity=51.0,
            recorded_at=curr_time - timedelta(minutes=20),
        )
        m_older = Measurement(
            id=2,
            refrigerator=self.frigo,
            sensor=self.sensor,
            temperature=4.5,
            humidity=50.0,
            recorded_at=curr_time,
        )
        with patch("DHT.ml_service.Measurement.objects") as mock_mgr:
            mock_qs = mock_mgr.filter.return_value.only.return_value.order_by.return_value
            mock_qs.__getitem__.return_value = [m_newer, m_older]
            self.assertIsNone(predict_temperature_15m(self.frigo))

    def test_invalid_non_finite_values_return_none(self):
        curr_time = timezone.now().replace(microsecond=0)
        for bad_temp, bad_hum in ((float("nan"), 50.0), (5.0, float("inf"))):
            with self.subTest(bad_temp=bad_temp, bad_hum=bad_hum):
                m_curr = Measurement(
                    id=2,
                    refrigerator=self.frigo,
                    sensor=self.sensor,
                    temperature=bad_temp,
                    humidity=bad_hum,
                    recorded_at=curr_time,
                )
                m_prev = Measurement(
                    id=1,
                    refrigerator=self.frigo,
                    sensor=self.sensor,
                    temperature=4.5,
                    humidity=50.0,
                    recorded_at=curr_time - timedelta(minutes=20),
                )
                with patch("DHT.ml_service.Measurement.objects") as mock_mgr:
                    mock_qs = mock_mgr.filter.return_value.only.return_value.order_by.return_value
                    mock_qs.__getitem__.return_value = [m_curr, m_prev]
                    self.assertIsNone(predict_temperature_15m(self.frigo))

    def test_missing_or_invalid_artifact_returns_none_without_blocking_dashboard(self):
        self._create_pair(timedelta(minutes=20))
        inc = Incident.objects.create(
            refrigerator=self.frigo,
            status=Incident.Status.OPEN,
            severity=Incident.Severity.HIGH_TEMP,
            trigger_temp=9.5,
            min_temp_observed=9.5,
            max_temp_observed=9.5,
            out_of_range_count=1,
        )

        # 1. Artefact absent
        with tempfile.TemporaryDirectory() as tmp_dir:
            missing_path = Path(tmp_dir) / "does_not_exist.joblib"
            with override_settings(ML_MODEL_C1_PATH=missing_path):
                clear_c1_model_cache()
                resp = self.client.get("/api/dashboard/?refrigerator=FRIGO-01")

            self.assertEqual(resp.status_code, status.HTTP_200_OK)
            self.assertIsNone(resp.data["prediction_15m"])
            self.assertEqual(resp.data["status"], "ALERT")
            self.assertEqual(resp.data["latest_measurement"]["temperature"], 4.8)
            self.assertEqual(resp.data["open_incident"]["id"], inc.id)
            self.assertEqual(len(resp.data["chart"]["timestamps"]), 2)
            self.assertEqual(len(resp.data["recent_measurements"]), 2)

            # 2. Artefact corrompu
            corrupt_path = Path(tmp_dir) / "corrupt.joblib"
            corrupt_path.write_bytes(b"not-a-joblib-file")
            with override_settings(ML_MODEL_C1_PATH=corrupt_path):
                clear_c1_model_cache()
                self.assertIsNone(predict_temperature_15m(self.frigo))

        # 3. Artefact avec schéma incompatible
        with patch("DHT.ml_service.joblib.load", return_value={"feature_names": ["wrong"]}):
            clear_c1_model_cache()
            self.assertIsNone(predict_temperature_15m(self.frigo))

        # 4. Erreur lors de model.predict() isolée
        broken_model = type("BrokenModel", (), {"predict": lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))})()
        with patch(
            "DHT.ml_service.load_c1_artifact",
            return_value={"model": broken_model, "feature_names": list(FEATURE_NAMES)},
        ):
            resp_err = self.client.get("/api/dashboard/?refrigerator=FRIGO-01")
            self.assertEqual(resp_err.status_code, status.HTTP_200_OK)
            self.assertIsNone(resp_err.data["prediction_15m"])
            self.assertEqual(resp_err.data["latest_measurement"]["temperature"], 4.8)

    def test_artifact_is_cached_in_memory_across_requests(self):
        self._create_pair(timedelta(minutes=20))
        real_load = __import__("joblib").load

        with patch("DHT.ml_service.joblib.load", side_effect=real_load) as mock_load:
            clear_c1_model_cache()
            r1 = self.client.get("/api/dashboard/?refrigerator=FRIGO-01")
            r2 = self.client.get("/api/dashboard/?refrigerator=FRIGO-01")
            self.assertEqual(r1.status_code, status.HTTP_200_OK)
            self.assertEqual(r2.status_code, status.HTTP_200_OK)
            self.assertIsNotNone(r1.data["prediction_15m"])
            self.assertAlmostEqual(r1.data["prediction_15m"], r2.data["prediction_15m"], places=10)
            self.assertEqual(mock_load.call_count, 1)


@override_settings(**TEST_SETTINGS)
class DjangoAdminConfigurationTests(APITestCase):
    def setUp(self):
        self.superuser = User.objects.create_superuser(
            username="admin_audit",
            email="admin@example.com",
            password="admin-password-123",
        )
        self.frigo = Refrigerator.objects.get(code="FRIGO-01")
        self.sensor = Sensor.objects.get(device_uid="esp8266-001")
        self.factory = RequestFactory()

    def test_all_seven_models_are_registered_in_admin(self):
        expected_models = {
            Refrigerator,
            Sensor,
            Measurement,
            Incident,
            Acknowledgment,
            Comment,
            Notification,
            Operateur,
            Reglages,
        }
        registered_dht_models = {
            model
            for model in admin.site._registry
            if model._meta.app_label == "DHT"
        }
        self.assertEqual(registered_dht_models, expected_models)

    def test_read_only_log_models_forbid_add_change_and_delete_in_admin(self):
        meas = Measurement.objects.create(
            refrigerator=self.frigo,
            sensor=self.sensor,
            temperature=5.0,
            humidity=50.0,
        )
        inc = Incident.objects.create(
            refrigerator=self.frigo,
            status=Incident.Status.OPEN,
            severity=Incident.Severity.HIGH_TEMP,
            trigger_temp=9.5,
            min_temp_observed=9.5,
            max_temp_observed=9.5,
            out_of_range_count=1,
        )
        ack = Acknowledgment.objects.create(
            incident=inc,
            user=self.superuser,
            role_at_ack=RoleChoices.TECHNICIAN,
            note="ACK admin test",
        )
        comm = Comment.objects.create(
            incident=inc,
            user=self.superuser,
            content="Commentaire admin test",
        )
        notif = Notification.objects.create(
            incident=inc,
            recipient_user=self.superuser,
            notification_type=Notification.NotificationType.ALERT,
            escalation_level=1,
            recipient_role=RoleChoices.TECHNICIAN,
            channel=Notification.Channel.EMAIL,
            recipient_address="admin@example.com",
            message="Alerte",
            delivery_status=Notification.DeliveryStatus.PENDING,
        )

        request = self.factory.get("/admin/")
        request.user = self.superuser
        self.client.force_login(self.superuser)

        log_objects = (meas, inc, ack, comm, notif)
        for obj in log_objects:
            model = type(obj)
            model_admin = admin.site._registry[model]
            model_name = model._meta.model_name
            with self.subTest(model=model_name):
                self.assertFalse(model_admin.has_add_permission(request))
                self.assertFalse(model_admin.has_change_permission(request, obj))
                self.assertFalse(model_admin.has_delete_permission(request, obj))

                list_resp = self.client.get(f"/admin/DHT/{model_name}/")
                self.assertEqual(list_resp.status_code, status.HTTP_200_OK)

                view_resp = self.client.get(f"/admin/DHT/{model_name}/{obj.pk}/change/")
                self.assertEqual(view_resp.status_code, status.HTTP_200_OK)

                add_resp = self.client.get(f"/admin/DHT/{model_name}/add/")
                self.assertEqual(add_resp.status_code, status.HTTP_403_FORBIDDEN)

                post_edit = self.client.post(f"/admin/DHT/{model_name}/{obj.pk}/change/", {})
                self.assertEqual(post_edit.status_code, status.HTTP_403_FORBIDDEN)

                del_resp = self.client.post(f"/admin/DHT/{model_name}/{obj.pk}/delete/", {"post": "yes"})
                self.assertEqual(del_resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_incident_inlines_are_strictly_read_only(self):
        incident_admin = admin.site._registry[Incident]
        self.assertEqual(
            tuple(incident_admin.inlines),
            (AcknowledgmentInline, CommentInline),
        )
        request = self.factory.get("/admin/")
        request.user = self.superuser
        for inline_cls in incident_admin.inlines:
            inline = inline_cls(Incident, admin.site)
            self.assertFalse(inline.can_delete)
            self.assertFalse(inline.has_add_permission(request))
            self.assertFalse(inline.has_change_permission(request))
            self.assertFalse(inline.has_delete_permission(request))

    def test_refrigerator_admin_validates_min_temp_lt_max_temp(self):
        bad_form = RefrigeratorAdminForm(
            data={
                "code": "FRIGO-BAD",
                "name": "Frigo Invalide",
                "location": "Labo",
                "min_temp": 8.0,
                "max_temp": 8.0,
                "is_active": True,
            }
        )
        self.assertFalse(bad_form.is_valid())
        self.assertIn(
            "La température minimale doit être strictement inférieure à la température maximale.",
            str(bad_form.errors),
        )

        self.client.force_login(self.superuser)
        resp_invalid = self.client.post(
            "/admin/DHT/refrigerator/add/",
            {
                "code": "FRIGO-BAD",
                "name": "Frigo Invalide",
                "location": "Labo",
                "min_temp": "9.0",
                "max_temp": "4.0",
                "is_active": "on",
            },
        )
        self.assertEqual(resp_invalid.status_code, status.HTTP_200_OK)
        self.assertContains(
            resp_invalid,
            "La température minimale doit être strictement inférieure à la température maximale.",
        )
        self.assertFalse(Refrigerator.objects.filter(code="FRIGO-BAD").exists())

        resp_valid = self.client.post(
            "/admin/DHT/refrigerator/add/",
            {
                "code": "FRIGO-02",
                "name": "Réfrigérateur 2",
                "location": "Annexe",
                "min_temp": "2.0",
                "max_temp": "8.0",
                "is_active": "on",
            },
        )
        self.assertEqual(resp_valid.status_code, status.HTTP_302_FOUND)
        self.assertTrue(Refrigerator.objects.filter(code="FRIGO-02").exists())

    def test_sensor_admin_allows_creating_sensor_with_read_only_timestamps(self):
        sensor_admin = admin.site._registry[Sensor]
        self.assertEqual(sensor_admin.readonly_fields, ("last_seen_at", "created_at"))

        self.client.force_login(self.superuser)
        list_resp = self.client.get("/admin/DHT/sensor/")
        self.assertEqual(list_resp.status_code, status.HTTP_200_OK)

        add_resp = self.client.post(
            "/admin/DHT/sensor/add/",
            {
                "refrigerator": self.frigo.pk,
                "device_uid": "esp8266-099",
                "sensor_type": "DHT11",
                "is_active": "on",
            },
        )
        self.assertEqual(add_resp.status_code, status.HTTP_302_FOUND)
        created_sensor = Sensor.objects.get(device_uid="esp8266-099")
        self.assertEqual(created_sensor.refrigerator_id, self.frigo.pk)
        self.assertIsNone(created_sensor.last_seen_at)


@override_settings(**TEST_SETTINGS)
class UsersAndGroupsParityTests(APITestCase):
    def setUp(self):
        self.frigo = Refrigerator.objects.get(code="FRIGO-01")

    def test_ensure_role_groups_is_idempotent_with_no_differentiated_permissions(self):
        existing_custom = Group.objects.create(name="CUSTOM_KEEP")
        ensure_role_groups()
        ensure_role_groups()

        expected_names = {
            RoleChoices.TECHNICIAN,
            RoleChoices.MANAGER,
            RoleChoices.CEO,
        }
        role_groups = Group.objects.filter(name__in=expected_names)
        self.assertEqual(role_groups.count(), 3)
        self.assertTrue(Group.objects.filter(pk=existing_custom.pk).exists())
        for grp in role_groups:
            self.assertEqual(grp.permissions.count(), 0)

    def test_django_admin_allows_creating_user_and_assigning_role_groups(self):
        ensure_role_groups()
        superuser = User.objects.create_superuser(
            username="admin_users",
            email="admin_users@example.com",
            password="admin-password-123",
        )
        self.client.force_login(superuser)

        self.assertIn(User, admin.site._registry)
        self.assertIn(Group, admin.site._registry)
        self.assertEqual(self.client.get("/admin/auth/user/").status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get("/admin/auth/group/").status_code, status.HTTP_200_OK)

        add_resp = self.client.post(
            "/admin/auth/user/add/",
            {
                "username": "op_manager",
                "usable_password": "true",
                "password1": "ComplexPass123!",
                "password2": "ComplexPass123!",
            },
        )
        self.assertEqual(add_resp.status_code, status.HTTP_302_FOUND)
        op_user = User.objects.get(username="op_manager")

        manager_group = Group.objects.get(name=RoleChoices.MANAGER)
        change_resp = self.client.post(
            f"/admin/auth/user/{op_user.pk}/change/",
            {
                "username": "op_manager",
                "first_name": "",
                "last_name": "",
                "email": "op_manager@example.com",
                "is_active": "on",
                "date_joined_0": op_user.date_joined.strftime("%Y-%m-%d"),
                "date_joined_1": op_user.date_joined.strftime("%H:%M:%S"),
                "groups": [str(manager_group.pk)],
            },
        )
        self.assertEqual(change_resp.status_code, status.HTTP_302_FOUND)
        op_user.refresh_from_db()
        self.assertTrue(op_user.groups.filter(name=RoleChoices.MANAGER).exists())

        self.client.logout()
        login_resp = self.client.post(
            "/api/auth/login/",
            {"username": "op_manager", "password": "ComplexPass123!"},
            format="json",
        )
        self.assertEqual(login_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(login_resp.data["role"], RoleChoices.MANAGER)

    def test_all_three_roles_have_equal_functional_capabilities(self):
        ensure_role_groups()
        roles = (RoleChoices.TECHNICIAN, RoleChoices.MANAGER, RoleChoices.CEO)

        for idx, role in enumerate(roles, start=1):
            with self.subTest(role=role):
                username = f"user_{role.lower()}"
                user = User.objects.create_user(
                    username=username,
                    email=f"{username}@example.com",
                    password="RolePassword123!",
                )
                user.groups.add(Group.objects.get(name=role))

                open_inc = Incident.objects.create(
                    refrigerator=self.frigo,
                    status=Incident.Status.OPEN,
                    severity=Incident.Severity.HIGH_TEMP,
                    trigger_temp=10.0,
                    min_temp_observed=10.0,
                    max_temp_observed=10.0,
                    out_of_range_count=1,
                )

                self.client.force_login(user)

                dash_resp = self.client.get("/api/dashboard/")
                self.assertEqual(dash_resp.status_code, status.HTTP_200_OK)

                ack_resp = self.client.post(
                    f"/api/incidents/{open_inc.pk}/ack/",
                    {"note": f"ACK par {role}"},
                    format="json",
                )
                self.assertEqual(ack_resp.status_code, status.HTTP_201_CREATED)
                self.assertEqual(ack_resp.data["role_at_ack"], role)

                comm_resp = self.client.post(
                    f"/api/incidents/{open_inc.pk}/comment/",
                    {"content": f"Commentaire par {role}"},
                    format="json",
                )
                self.assertEqual(comm_resp.status_code, status.HTTP_201_CREATED)

                closed_at = timezone.now()
                Incident.objects.filter(pk=open_inc.pk).update(
                    status=Incident.Status.CLOSED,
                    is_acknowledged=True,
                    closed_at=closed_at,
                    duration_seconds=30 * idx,
                )
                arch_resp = self.client.post(f"/api/incidents/{open_inc.pk}/archive/")
                self.assertEqual(arch_resp.status_code, status.HTTP_200_OK)
                self.assertEqual(arch_resp.data["status"], Incident.Status.ARCHIVED)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_escalation_delays_and_role_routing_with_mocks(
        self, mock_send_mail, mock_telebot
    ):
        self.assertEqual(
            ESCALATION_RULES,
            (
                (1, RoleChoices.TECHNICIAN, 0),
                (2, RoleChoices.MANAGER, 3600),
                (3, RoleChoices.CEO, 7200),
            ),
        )
        ensure_role_groups()

        tech = User.objects.create_user(username="t1", email="t1@example.com", password="p")
        mgr = User.objects.create_user(username="m1", email="m1@example.com", password="p")
        ceo = User.objects.create_user(username="c1", email="c1@example.com", password="p")
        tech.groups.add(Group.objects.get(name=RoleChoices.TECHNICIAN))
        mgr.groups.add(Group.objects.get(name=RoleChoices.MANAGER))
        ceo.groups.add(Group.objects.get(name=RoleChoices.CEO))

        self.assertEqual(get_email_recipients(RoleChoices.TECHNICIAN), [("t1@example.com", tech)])
        self.assertEqual(get_email_recipients(RoleChoices.MANAGER), [("m1@example.com", mgr)])
        self.assertEqual(get_email_recipients(RoleChoices.CEO), [("c1@example.com", ceo)])
        self.assertEqual(get_telegram_recipients(RoleChoices.TECHNICIAN), [("1001", None)])
        self.assertEqual(get_telegram_recipients(RoleChoices.MANAGER), [("1002", None)])
        self.assertEqual(get_telegram_recipients(RoleChoices.CEO), [("1003", None)])

        inc = Incident.objects.create(
            refrigerator=self.frigo,
            status=Incident.Status.OPEN,
            severity=Incident.Severity.HIGH_TEMP,
            trigger_temp=10.5,
            min_temp_observed=10.5,
            max_temp_observed=10.5,
            out_of_range_count=1,
        )
        sent = process_incident_escalations(inc, now=inc.opened_at + timedelta(hours=2, minutes=1))
        self.assertEqual(sent, 6)
        self.assertEqual(mock_send_mail.call_count, 3)
        self.assertEqual(mock_telebot.return_value.send_message.call_count, 3)


class MqttConfigurationStep1Tests(APITestCase):
    def test_paho_mqtt_importable_and_default_settings_loaded(self):
        import paho.mqtt.client as mqtt
        from projet.settings import _get_int_env

        self.assertTrue(hasattr(mqtt, "Client"))
        self.assertEqual(django_settings.MQTT_BROKER_HOST, "127.0.0.1")
        self.assertEqual(django_settings.MQTT_BROKER_PORT, 1883)
        self.assertEqual(django_settings.MQTT_TOPIC, "coldchain/measurements")
        self.assertEqual(django_settings.MQTT_QOS, 0)
        self.assertEqual(django_settings.MQTT_KEEPALIVE, 60)
        self.assertEqual(django_settings.MQTT_CLIENT_ID, "coldchain-django-subscriber")
        with patch.dict("os.environ", {"MQTT_BROKER_PORT": ""}, clear=False):
            self.assertEqual(_get_int_env("MQTT_BROKER_PORT", 1883), 1883)


@override_settings(**TEST_SETTINGS)
class SharedIngestionServiceTests(APITestCase):
    def setUp(self):
        self.frigo = Refrigerator.objects.get(code="FRIGO-01")
        self.sensor = Sensor.objects.get(device_uid="esp8266-001")

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_ingest_measurement_updates_sensor_and_manages_incident_lifecycle(
        self, mock_send_mail, mock_telebot
    ):
        # 1. Ouverture LOW_TEMP avec device_uid explicite
        m1 = ingest_measurement(
            temperature=1.2,
            humidity=52.0,
            device_uid="esp8266-001",
            allow_default_device=False,
        )
        self.sensor.refresh_from_db()
        self.assertEqual(m1.refrigerator_id, self.frigo.id)
        self.assertEqual(m1.sensor_id, self.sensor.id)
        self.assertEqual(self.sensor.last_seen_at, m1.recorded_at)
        inc = Incident.objects.get()
        self.assertEqual(inc.status, Incident.Status.OPEN)
        self.assertEqual(inc.severity, Incident.Severity.LOW_TEMP)
        self.assertEqual(mock_send_mail.call_count, 1)
        self.assertEqual(mock_telebot.return_value.send_message.call_count, 1)

        # 2. Mise à jour de l'incident ouvert (passage HIGH_TEMP)
        ingest_measurement(temperature=9.4, humidity=54.0, device_uid="esp8266-001")
        inc.refresh_from_db()
        self.assertEqual(inc.status, Incident.Status.OPEN)
        self.assertEqual(inc.severity, Incident.Severity.HIGH_TEMP)
        self.assertEqual(inc.out_of_range_count, 2)
        self.assertEqual(inc.min_temp_observed, 1.2)
        self.assertEqual(inc.max_temp_observed, 9.4)

        # 3. Fermeture automatique et notification de résolution mockée
        # (1 alerte au 1er relevé + 1 alerte au 2e relevé hors plage + 1 résolution)
        ingest_measurement(temperature=5.0, humidity=50.0, device_uid="esp8266-001")
        inc.refresh_from_db()
        self.assertEqual(inc.status, Incident.Status.CLOSED)
        self.assertIsNotNone(inc.closed_at)
        self.assertIsNotNone(inc.duration_seconds)
        self.assertEqual(mock_send_mail.call_count, 3)
        self.assertEqual(mock_telebot.return_value.send_message.call_count, 3)

    def test_ingest_measurement_rejects_unknown_inactive_and_invalid_inputs(self):
        with self.assertRaises(SensorNotFoundError):
            ingest_measurement(temperature=5.0, humidity=50.0, device_uid="unknown-999")

        with self.assertRaises(InactiveEntityError) as ctx_req:
            ingest_measurement(
                temperature=5.0,
                humidity=50.0,
                device_uid=None,
                allow_default_device=False,
            )
        self.assertEqual(ctx_req.exception.field, "device_uid")

        with self.assertRaises(InactiveEntityError) as ctx_nan:
            ingest_measurement(
                temperature=float("nan"),
                humidity=50.0,
                device_uid="esp8266-001",
            )
        self.assertEqual(ctx_nan.exception.field, "temperature")

        self.sensor.is_active = False
        self.sensor.save(update_fields=["is_active"])
        with self.assertRaises(InactiveEntityError) as ctx_sensor:
            ingest_measurement(temperature=5.0, humidity=50.0, device_uid="esp8266-001")
        self.assertEqual(ctx_sensor.exception.field, "device_uid")

        self.sensor.is_active = True
        self.sensor.save(update_fields=["is_active"])
        self.frigo.is_active = False
        self.frigo.save(update_fields=["is_active"])
        with self.assertRaises(InactiveEntityError) as ctx_fridge:
            ingest_measurement(temperature=5.0, humidity=50.0, device_uid="esp8266-001")
        self.assertEqual(ctx_fridge.exception.field, "refrigerator")

        self.assertEqual(Measurement.objects.count(), 0)
        self.assertEqual(Incident.objects.count(), 0)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_ingest_measurement_isolates_notification_failures(
        self, mock_send_mail, mock_telebot
    ):
        mock_send_mail.side_effect = RuntimeError("SMTP unavailable")
        mock_telebot.return_value.send_message.side_effect = RuntimeError("Telegram unavailable")

        m = ingest_measurement(temperature=10.5, humidity=55.0, device_uid="esp8266-001")
        self.assertEqual(Measurement.objects.count(), 1)
        self.assertEqual(m.temperature, 10.5)
        self.assertEqual(Incident.objects.filter(status=Incident.Status.OPEN).count(), 1)


class MqttPayloadValidationStep3Tests(APITestCase):
    def test_valid_mqtt_json_payload_bytes_and_str(self):
        parsed_str = parse_mqtt_measurement_payload(
            '{"temperature": 5.2, "humidity": 65.0, "device_uid": " esp8266-001 "}'
        )
        self.assertEqual(
            parsed_str,
            {"temperature": 5.2, "humidity": 65.0, "device_uid": "esp8266-001"},
        )

        parsed_bytes = parse_mqtt_measurement_payload(
            b'{"temperature": -10, "humidity": 120, "device_uid": "esp8266-001"}'
        )
        self.assertEqual(
            parsed_bytes,
            {"temperature": -10.0, "humidity": 120.0, "device_uid": "esp8266-001"},
        )

    def test_invalid_json_or_non_utf8_rejected(self):
        for bad_raw in ("{bad json", "", b"\xff\xfe", 123, None):
            with self.subTest(bad_raw=bad_raw):
                with self.assertRaises(MqttPayloadError) as ctx:
                    parse_mqtt_measurement_payload(bad_raw)
                self.assertEqual(ctx.exception.field, "payload")

    def test_non_object_json_rejected(self):
        for non_obj in ("[1, 2, 3]", '"hello"', "42", "true", "null"):
            with self.subTest(non_obj=non_obj):
                with self.assertRaises(MqttPayloadError) as ctx:
                    parse_mqtt_measurement_payload(non_obj)
                self.assertEqual(ctx.exception.field, "payload")

    def test_missing_required_fields_rejected(self):
        for missing_field, raw in (
            ("temperature", '{"humidity": 65.0, "device_uid": "esp8266-001"}'),
            ("humidity", '{"temperature": 5.2, "device_uid": "esp8266-001"}'),
            ("device_uid", '{"temperature": 5.2, "humidity": 65.0}'),
        ):
            with self.subTest(missing_field=missing_field):
                with self.assertRaises(MqttPayloadError) as ctx:
                    parse_mqtt_measurement_payload(raw)
                self.assertEqual(ctx.exception.field, missing_field)

    def test_boolean_string_nan_and_infinite_values_rejected(self):
        bad_cases = (
            ("temperature", '{"temperature": true, "humidity": 65.0, "device_uid": "esp8266-001"}'),
            ("humidity", '{"temperature": 5.2, "humidity": false, "device_uid": "esp8266-001"}'),
            ("temperature", '{"temperature": "5.2", "humidity": 65.0, "device_uid": "esp8266-001"}'),
            ("humidity", '{"temperature": 5.2, "humidity": "65.0", "device_uid": "esp8266-001"}'),
            ("payload", '{"temperature": NaN, "humidity": 65.0, "device_uid": "esp8266-001"}'),
            ("payload", '{"temperature": 5.2, "humidity": Infinity, "device_uid": "esp8266-001"}'),
            ("payload", '{"temperature": -Infinity, "humidity": 65.0, "device_uid": "esp8266-001"}'),
            ("temperature", '{"temperature": null, "humidity": 65.0, "device_uid": "esp8266-001"}'),
        )
        for expected_field, raw in bad_cases:
            with self.subTest(raw=raw):
                with self.assertRaises(InactiveEntityError) as ctx:
                    parse_mqtt_measurement_payload(raw)
                self.assertEqual(ctx.exception.field, expected_field)

    def test_empty_or_wrong_type_device_uid_rejected(self):
        for raw in (
            '{"temperature": 5.2, "humidity": 65.0, "device_uid": ""}',
            '{"temperature": 5.2, "humidity": 65.0, "device_uid": "   "}',
            '{"temperature": 5.2, "humidity": 65.0, "device_uid": 101}',
            '{"temperature": 5.2, "humidity": 65.0, "device_uid": null}',
            '{"temperature": 5.2, "humidity": 65.0, "device_uid": true}',
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(InactiveEntityError) as ctx:
                    parse_mqtt_measurement_payload(raw)
                self.assertEqual(ctx.exception.field, "device_uid")


@override_settings(**TEST_SETTINGS)
class MqttSubscriberStep4Tests(APITestCase):
    def setUp(self):
        self.frigo = Refrigerator.objects.get(code="FRIGO-01")
        self.sensor = Sensor.objects.get(device_uid="esp8266-001")

    @patch("DHT.mqtt_subscriber.mqtt.Client")
    def test_build_client_subscribes_to_coldchain_topic_with_qos0_and_handles_disconnects(
        self, mock_client_cls
    ):
        import paho.mqtt.client as mqtt

        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client

        client = build_mqtt_client()
        self.assertIs(client, mock_client)
        mock_client_cls.assert_called_once_with(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id="coldchain-django-subscriber",
            reconnect_on_failure=True,
        )

        # Connexion acceptée (reason_code = 0) -> abonnement topic & QoS 0
        client.on_connect(mock_client, None, None, 0, None)
        mock_client.subscribe.assert_called_once_with("coldchain/measurements", qos=0)

        # Connexion refusée -> aucun abonnement
        mock_client.subscribe.reset_mock()
        client.on_connect(mock_client, None, None, 5, None)
        mock_client.subscribe.assert_not_called()

        # Déconnexions propre et inattendue -> ne relancent pas de nouvelle boucle
        client.on_disconnect(mock_client, None, None, 0, None)
        client.on_disconnect(mock_client, None, None, 7, None)
        mock_client.loop_forever.assert_not_called()
        mock_client.loop_start.assert_not_called()

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    @patch("DHT.mqtt_subscriber.mqtt.Client")
    def test_on_message_ingests_valid_payload_via_shared_service_with_mocks(
        self, mock_client_cls, mock_send_mail, mock_telebot
    ):
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client

        client = build_mqtt_client()
        msg = SimpleNamespace(
            topic="coldchain/measurements",
            payload=b'{"temperature": 10.2, "humidity": 58.0, "device_uid": "esp8266-001"}',
        )
        client.on_message(mock_client, None, msg)

        self.sensor.refresh_from_db()
        self.assertEqual(Measurement.objects.count(), 1)
        m = Measurement.objects.get()
        self.assertEqual(m.temperature, 10.2)
        self.assertEqual(m.humidity, 58.0)
        self.assertEqual(m.sensor_id, self.sensor.id)
        self.assertEqual(self.sensor.last_seen_at, m.recorded_at)
        self.assertEqual(Incident.objects.filter(status=Incident.Status.OPEN).count(), 1)
        mock_send_mail.assert_called_once()
        mock_telebot.return_value.send_message.assert_called_once()

    @patch("DHT.mqtt_subscriber.ingest_measurement")
    def test_invalid_payload_does_not_call_ingest_measurement(self, mock_ingest):
        result = process_mqtt_message(
            b'{"temperature": "not-a-number", "humidity": 50.0, "device_uid": "esp8266-001"}',
            topic="coldchain/measurements",
        )
        self.assertIsNone(result)
        mock_ingest.assert_not_called()
        self.assertEqual(Measurement.objects.count(), 0)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    @patch("DHT.mqtt_subscriber.close_old_connections")
    @patch("DHT.mqtt_subscriber.mqtt.Client")
    def test_ingestion_error_is_isolated_and_subsequent_valid_messages_still_process(
        self, mock_client_cls, mock_close_old, mock_send_mail, mock_telebot
    ):
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        client = build_mqtt_client()

        # Message 1 : capteur inconnu -> ignoré proprement sans lever d'exception
        client.on_message(
            mock_client,
            None,
            SimpleNamespace(
                topic="coldchain/measurements",
                payload=b'{"temperature": 5.0, "humidity": 50.0, "device_uid": "unknown-sensor"}',
            ),
        )
        self.assertEqual(Measurement.objects.count(), 0)

        # Message 2 : erreur DB inattendue simulée -> isolée sans arrêter le subscriber
        with patch("DHT.mqtt_subscriber.ingest_measurement", side_effect=RuntimeError("DB locked")):
            client.on_message(
                mock_client,
                None,
                SimpleNamespace(
                    topic="coldchain/measurements",
                    payload=b'{"temperature": 5.0, "humidity": 50.0, "device_uid": "esp8266-001"}',
                ),
            )
        self.assertEqual(Measurement.objects.count(), 0)

        # Message 3 : message valide suivant toujours traité normalement
        client.on_message(
            mock_client,
            None,
            SimpleNamespace(
                topic="coldchain/measurements",
                payload=b'{"temperature": 5.4, "humidity": 51.0, "device_uid": "esp8266-001"}',
            ),
        )
        self.assertEqual(Measurement.objects.count(), 1)
        self.assertEqual(Measurement.objects.get().temperature, 5.4)
        self.assertGreaterEqual(mock_close_old.call_count, 6)

    @patch("DHT.mqtt_subscriber.close_old_connections")
    @patch("DHT.mqtt_subscriber.mqtt.Client")
    def test_run_mqtt_subscriber_command_connects_and_stops_cleanly_on_ctrl_c(
        self, mock_client_cls, mock_close_old
    ):
        mock_client = MagicMock()
        mock_client.loop_forever.side_effect = KeyboardInterrupt()
        mock_client_cls.return_value = mock_client

        out = StringIO()
        call_command("run_mqtt_subscriber", stdout=out)

        mock_client.connect.assert_called_once_with("127.0.0.1", 1883, keepalive=60)
        mock_client.loop_forever.assert_called_once_with()
        mock_client.disconnect.assert_called_once_with()
        mock_client.loop_start.assert_not_called()
        mock_close_old.assert_called()
        self.assertIn("Subscriber MQTT arrêté proprement.", out.getvalue())

        # Vérifie aussi un appel direct de run_mqtt_subscriber()
        mock_client.reset_mock()
        mock_client.loop_forever.side_effect = None
        run_mqtt_subscriber(host="127.0.0.1", port=1883, keepalive=60)
        mock_client.connect.assert_called_once_with("127.0.0.1", 1883, keepalive=60)
        mock_client.loop_forever.assert_called_once_with()
        mock_client.disconnect.assert_called_once_with()


@override_settings(**TEST_SETTINGS)
class ReglagesSimulationAndDashboardEnhancementsTests(APITestCase):
    def setUp(self):
        self.frigo = Refrigerator.objects.get(code="FRIGO-01")
        self.sensor = Sensor.objects.get(device_uid="esp8266-001")
        self.user = User.objects.create_user(
            username="sim_op",
            email="sim_op@example.com",
            password="sim-password-123",
        )

    def test_reglages_admin_registration_and_validation(self):
        self.assertIn(Reglages, admin.site._registry)
        bad_form = ReglagesAdminForm(
            data={
                "min_temp": 9.0,
                "max_temp": 8.0,
                "period_seconds": 1200,
                "simulation_enabled": False,
                "simulation_interval_seconds": 20,
            }
        )
        self.assertFalse(bad_form.is_valid())

        good_form = ReglagesAdminForm(
            data={
                "min_temp": 1.5,
                "max_temp": 7.5,
                "period_seconds": 1200,
                "simulation_enabled": True,
                "simulation_interval_seconds": 20,
            }
        )
        self.assertTrue(good_form.is_valid())

    def test_settings_api_updates_reglages_and_active_refrigerators(self):
        anon_patch = self.client.patch(
            "/api/settings/",
            {"simulation_enabled": True},
            format="json",
        )
        self.assertEqual(anon_patch.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_login(self.user)
        resp = self.client.patch(
            "/api/settings/",
            {
                "min_temp": 3.0,
                "max_temp": 7.0,
                "period_seconds": 1200,
                "simulation_enabled": True,
                "simulation_interval_seconds": 20,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data["simulation_enabled"])

        self.frigo.refresh_from_db()
        self.assertEqual(self.frigo.min_temp, 3.0)
        self.assertEqual(self.frigo.max_temp, 7.0)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_simulation_steps_advance_by_20m_trigger_ai_and_escalate_by_count(
        self, mock_send_mail, mock_telebot
    ):
        self.client.force_login(self.user)

        # 2 pas normaux espacés exactement de 20 min -> prédiction IA activée
        s1 = self.client.post(
            "/api/simulation/step/",
            {"scenario": "normal"},
            format="json",
        )
        self.assertEqual(s1.status_code, status.HTTP_201_CREATED)
        s2 = self.client.post(
            "/api/simulation/step/",
            {"scenario": "normal"},
            format="json",
        )
        self.assertEqual(s2.status_code, status.HTTP_201_CREATED)

        m1, m2 = Measurement.objects.order_by("id")
        self.assertEqual((m2.recorded_at - m1.recorded_at).total_seconds(), 1200)

        dash_norm = self.client.get("/api/dashboard/?refrigerator=FRIGO-01&source=simulation")
        self.assertEqual(dash_norm.status_code, status.HTTP_200_OK)
        self.assertIsNotNone(dash_norm.data["prediction_15m"])

        # 7 relevés hors plage (haut) -> escalade simulée N1 (relevé 1), N2 (relevé 4), N3 (relevé 7)
        for _ in range(7):
            step = self.client.post(
                "/api/simulation/step/",
                {"scenario": "high"},
                format="json",
            )
            self.assertEqual(step.status_code, status.HTTP_201_CREATED)

        incident = Incident.objects.get(status=Incident.Status.OPEN)
        self.assertEqual(incident.source, SourceChoices.SIMULATION)
        self.assertEqual(incident.out_of_range_count, 7)
        self.assertEqual(incident.escalation_level, 3)

        # Simulation : aucun envoi réel Gmail/Telegram, notifications marquées SIMULATION / SIMULATED
        mock_send_mail.assert_not_called()
        mock_telebot.assert_not_called()
        sim_notifs = Notification.objects.filter(incident=incident)
        self.assertGreaterEqual(sim_notifs.count(), 12)
        self.assertTrue(
            all(
                n.channel == Notification.Channel.SIMULATION
                and n.delivery_status == Notification.DeliveryStatus.SIMULATED
                for n in sim_notifs
            )
        )

        dash_inc = self.client.get("/api/dashboard/?refrigerator=FRIGO-01&source=simulation")
        self.assertEqual(
            len(dash_inc.data["open_incident"]["notifications"]),
            sim_notifs.count(),
        )

    def test_high_severity_after_5_hours_range_6h_stats_and_preventive_ai_alert(self):
        now = timezone.now().replace(microsecond=0)
        Measurement.objects.create(
            refrigerator=self.frigo,
            sensor=self.sensor,
            temperature=3.0,
            humidity=40.0,
            recorded_at=now - timedelta(hours=8),
        )
        Measurement.objects.create(
            refrigerator=self.frigo,
            sensor=self.sensor,
            temperature=4.0,
            humidity=50.0,
            recorded_at=now - timedelta(hours=2, minutes=20),
        )
        Measurement.objects.create(
            refrigerator=self.frigo,
            sensor=self.sensor,
            temperature=7.0,
            humidity=60.0,
            recorded_at=now - timedelta(hours=2),
        )

        inc = Incident.objects.create(
            refrigerator=self.frigo,
            status=Incident.Status.OPEN,
            severity=Incident.Severity.HIGH_TEMP,
            opened_at=now - timedelta(hours=5, minutes=1),
            trigger_temp=9.0,
            min_temp_observed=9.0,
            max_temp_observed=9.5,
            out_of_range_count=2,
        )
        self.assertTrue(inc.is_high_severity)

        with patch("DHT.api.predict_temperature_15m", return_value=8.49):
            dash_resp = self.client.get("/api/dashboard/?refrigerator=FRIGO-01&range=6h")

        self.assertEqual(dash_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(dash_resp.data["prediction_alert"])
        self.assertEqual(dash_resp.data["prediction_status"], "PREDICTION_ALERT")
        self.assertEqual(
            dash_resp.data["prediction_alert_message"],
            "Alerte préventive · Vérifier le frigo",
        )
        self.assertTrue(dash_resp.data["open_incident"]["is_high_severity"])
        self.assertEqual(
            dash_resp.data["open_incident"]["severity_level_label"],
            "Gravité élevée (≥ 5 h)",
        )

        # La mesure à -8h est exclue de range=6h -> stats sur 4.0 et 7.0
        stats = dash_resp.data["chart"]["stats"]
        self.assertEqual(len(dash_resp.data["chart"]["timestamps"]), 2)
        self.assertEqual(stats["min_temp"], 4.0)
        self.assertEqual(stats["avg_temp"], 5.5)
        self.assertEqual(stats["max_temp"], 7.0)

    def test_run_simulation_management_command_once_force(self):
        out = StringIO()
        call_command("run_simulation", once=True, force=True, scenario="normal", stdout=out)
        self.assertIn("Relevé simulé", out.getvalue())
        self.assertEqual(Measurement.objects.filter(source=SourceChoices.SIMULATION).count(), 1)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_boundary_2_and_8_conform_but_1_9_and_8_1_trigger_incidents(
        self, mock_send_mail, mock_telebot
    ):
        for temp in (2.0, 8.0):
            resp = self.client.post("/post/", {"temperature": temp, "humidity": 55.0}, format="json")
            self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Incident.objects.count(), 0)

        self.client.post("/post/", {"temperature": 1.9, "humidity": 55.0}, format="json")
        inc1 = Incident.objects.get()
        self.assertEqual(inc1.severity, Incident.Severity.LOW_TEMP)
        self.client.post("/post/", {"temperature": 5.0, "humidity": 55.0}, format="json")
        inc1.refresh_from_db()
        self.assertEqual(inc1.status, Incident.Status.CLOSED)

        self.client.post("/post/", {"temperature": 8.1, "humidity": 55.0}, format="json")
        self.assertEqual(Incident.objects.filter(status=Incident.Status.OPEN).count(), 1)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_full_simulated_cycle_produces_1_incident_9_outliers_8_4_to_11_2_and_closes_at_7_1(
        self, mock_send_mail, mock_telebot
    ):
        self.client.force_login(self.user)
        for _ in range(15):
            resp = self.client.post("/api/simulation/step/", {"scenario": "auto"}, format="json")
            self.assertEqual(resp.status_code, status.HTTP_201_CREATED)

        self.assertEqual(Measurement.objects.filter(source=SourceChoices.SIMULATION).count(), 15)
        self.assertEqual(Incident.objects.filter(source=SourceChoices.SIMULATION).count(), 1)
        inc = Incident.objects.get(source=SourceChoices.SIMULATION)
        self.assertEqual(inc.status, Incident.Status.CLOSED)
        self.assertEqual(inc.out_of_range_count, 9)
        self.assertEqual(inc.min_temp_observed, 8.4)
        self.assertEqual(inc.max_temp_observed, 11.2)
        self.assertIsNotNone(inc.closed_at)
        mock_send_mail.assert_not_called()
        mock_telebot.assert_not_called()

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_real_escalation_per_reading_manager_at_4th_ceo_at_7th_and_demo_alerts_once(
        self, mock_send_mail, mock_telebot
    ):
        # 1) Flux réel : relevés 1-3 -> Tech uniquement ; 4-6 -> Tech+Manager ; 7+ -> Tech+Manager+CEO
        for idx in range(1, 8):
            self.client.post("/post/", {"temperature": 9.0 + idx * 0.1, "humidity": 60.0}, format="json")
            emails_for_reading = [
                c.args[3][0] for c in mock_send_mail.call_args_list
            ]
            if idx < 4:
                self.assertNotIn("manager-fallback@example.com", emails_for_reading)
                self.assertNotIn("ceo-fallback@example.com", emails_for_reading)
            elif idx < 7:
                self.assertIn("manager-fallback@example.com", emails_for_reading)
                self.assertNotIn("ceo-fallback@example.com", emails_for_reading)
            else:
                self.assertIn("ceo-fallback@example.com", emails_for_reading)

        # 2) Option démo 1 fois en simulation : vrais envois aux relevés 1, 4 et 7 puis auto-désactivation
        mock_send_mail.reset_mock()
        mock_telebot.return_value.send_message.reset_mock()
        reglages = Reglages.get_solo()
        reglages.demo_alerts_once = True
        reglages.save()

        self.client.force_login(self.user)
        for _ in range(15):
            self.client.post("/api/simulation/step/", {"scenario": "auto"}, format="json")

        reglages.refresh_from_db()
        self.assertFalse(reglages.demo_alerts_once)
        sent_to = [c.args[3][0] for c in mock_send_mail.call_args_list]
        self.assertEqual(
            sent_to,
            [
                "tech-fallback@example.com",
                "manager-fallback@example.com",
                "ceo-fallback@example.com",
            ],
        )

    def test_user_cannot_ack_for_another_role_or_duplicate_same_role(self):
        tech_group, _ = Group.objects.get_or_create(name=RoleChoices.TECHNICIAN)
        self.user.groups.set([tech_group])
        Operateur.objects.update_or_create(
            user=self.user,
            defaults={"role": RoleChoices.TECHNICIAN, "email": "sim_op@example.com"},
        )
        inc = Incident.objects.create(
            refrigerator=self.frigo,
            status=Incident.Status.OPEN,
            severity=Incident.Severity.HIGH_TEMP,
            trigger_temp=9.5,
            min_temp_observed=9.5,
            max_temp_observed=9.5,
            out_of_range_count=1,
        )

        self.client.force_login(self.user)
        forbid = self.client.post(
            f"/api/incidents/{inc.id}/ack/",
            {"role": RoleChoices.MANAGER, "note": "usurpation"},
            format="json",
        )
        self.assertEqual(forbid.status_code, status.HTTP_403_FORBIDDEN)

        first_ack = self.client.post(
            f"/api/incidents/{inc.id}/ack/",
            {"note": "Premier ACK tech"},
            format="json",
        )
        self.assertEqual(first_ack.status_code, status.HTTP_201_CREATED)

        dup_ack = self.client.post(
            f"/api/incidents/{inc.id}/ack/",
            {"note": "Doublon tech"},
            format="json",
        )
        self.assertEqual(dup_ack.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("DHT.notifications.telebot.TeleBot")
    @patch("DHT.notifications.send_mail")
    def test_sensor_api_requires_key_validates_bounds_and_returns_periode(
        self, mock_send_mail, mock_telebot
    ):
        with override_settings(SENSOR_API_KEY="secret-sensor-key"):
            no_key = self.client.post(
                "/api/releves/",
                {"temperature": 5.5, "humidity": 65.0},
                format="json",
            )
            self.assertEqual(no_key.status_code, status.HTTP_401_UNAUTHORIZED)

            bad_key = self.client.post(
                "/api/releves/",
                {"temperature": 5.5, "humidity": 65.0},
                format="json",
                HTTP_X_API_KEY="wrong-key",
            )
            self.assertEqual(bad_key.status_code, status.HTTP_401_UNAUTHORIZED)

            bad_hum = self.client.post(
                "/api/releves/",
                {"temperature": 5.5, "humidity": 150.0},
                format="json",
                HTTP_X_API_KEY="secret-sensor-key",
            )
            self.assertEqual(bad_hum.status_code, status.HTTP_400_BAD_REQUEST)

            ok = self.client.post(
                "/api/releves/",
                {"temperature": 5.5, "humidity": 65.0},
                format="json",
                HTTP_X_API_KEY="secret-sensor-key",
            )
            self.assertEqual(ok.status_code, status.HTTP_201_CREATED)
            self.assertEqual(ok.data["source"], SourceChoices.REAL)
            self.assertEqual(ok.data["periode"], 1200)

    def test_multi_tab_simulation_guard_prevents_duplicate_within_interval(self):
        self.client.force_login(self.user)
        r1 = self.client.post(
            "/api/simulation/step/",
            {"scenario": "auto", "auto": True},
            format="json",
        )
        self.assertEqual(r1.status_code, status.HTTP_201_CREATED)
        self.assertTrue(r1.data["created"])

        r2 = self.client.post(
            "/api/simulation/step/",
            {"scenario": "auto", "auto": True},
            format="json",
        )
        self.assertEqual(r2.status_code, status.HTTP_200_OK)
        self.assertFalse(r2.data["created"])
        self.assertEqual(Measurement.objects.filter(source=SourceChoices.SIMULATION).count(), 1)

    @patch.dict(
        "os.environ",
        {
            "DEMO_TECHNICIAN_PASSWORD": "EnvTechPassword1!",
            "DEMO_MANAGER_PASSWORD": "EnvMgrPassword1!",
            "DEMO_CEO_PASSWORD": "EnvCeoPassword1!",
        },
    )
    def test_prepare_demo_command_creates_accounts_settings_and_full_cycle(self):
        out = StringIO()
        call_command("prepare_demo", reset_sim=True, stdout=out)
        self.assertIn("Démo prête", out.getvalue())
        self.assertEqual(Operateur.objects.count(), 3)
        self.assertEqual(Measurement.objects.filter(source=SourceChoices.SIMULATION).count(), 15)
        inc = Incident.objects.get(source=SourceChoices.SIMULATION)
        self.assertEqual(inc.status, Incident.Status.CLOSED)
        self.assertEqual(inc.out_of_range_count, 9)





