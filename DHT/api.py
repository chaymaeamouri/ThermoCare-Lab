import csv
from datetime import datetime, time, timedelta
import hmac
import logging
from django.conf import settings
from django.contrib.auth import authenticate, login, logout
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from rest_framework import generics, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from .models import (
    Acknowledgment,
    Comment,
    Incident,
    Measurement,
    Refrigerator,
    Reglages,
    RoleChoices,
    Sensor,
    SourceChoices,
)
from .ml_service import predict_temperature_15m
from .notifications import resolve_user_role
from .serializers import (
    AcknowledgmentCreateSerializer,
    AcknowledgmentSerializer,
    ArchivedIncidentSerializer,
    CommentCreateSerializer,
    CommentSerializer,
    DHT11serialize,
    IncidentDetailSerializer,
    LoginSerializer,
    MeasurementHistorySerializer,
    OpenIncidentSummarySerializer,
    RefrigeratorSummarySerializer,
    ReglagesSerializer,
    SensorReleveSerializer,
)
from .services import (
    InactiveEntityError,
    SensorNotFoundError,
    generate_simulated_measurement,
    ingest_measurement,
)

logger = logging.getLogger(__name__)
DEFAULT_DASHBOARD_LIMIT = 100
MAX_MEASUREMENTS_LIMIT = 5000

RANGE_DELTAS = {
    "1h": timedelta(hours=1),
    "6h": timedelta(hours=6),
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}


def _parse_datetime_param(raw_value, param_name, *, end_of_day=False):
    dt = parse_datetime(raw_value)
    if dt is None:
        parsed_date = parse_date(raw_value)
        if parsed_date is not None:
            dt = datetime.combine(
                parsed_date,
                time.max if end_of_day else time.min,
            )
    if dt is None:
        raise ValidationError(
            {
                param_name: (
                    f"Format de date invalide pour '{param_name}'. "
                    "Utilisez ISO 8601 (ex: 2026-11-12T09:00:00Z) ou YYYY-MM-DD."
                )
            }
        )
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


def _resolve_refrigerator(code, *, fallback_to_default=False):
    if code is not None:
        code = code.strip()
        if not code:
            raise ValidationError({"refrigerator": "Le code du réfrigérateur ne peut pas être vide."})
        refrigerator = Refrigerator.objects.filter(code=code).first()
        if refrigerator is None:
            raise ValidationError(
                {"refrigerator": f"Réfrigérateur '{code}' introuvable."}
            )
        return refrigerator

    if not fallback_to_default:
        return None

    return (
        Refrigerator.objects.filter(is_active=True).order_by("id").first()
        or Refrigerator.objects.order_by("id").first()
    )


def _resolve_source_param(raw_source, *, allow_none=True):
    if raw_source is None or not str(raw_source).strip():
        return None if allow_none else SourceChoices.REAL
    normalized = str(raw_source).strip().lower()
    if normalized not in (SourceChoices.REAL, SourceChoices.SIMULATION):
        raise ValidationError(
            {"source": "Valeurs autorisées : reel, simulation."}
        )
    return normalized


def _filter_measurements(request, *, default_range="all"):
    refrigerator_code = request.query_params.get("refrigerator")
    refrigerator = _resolve_refrigerator(refrigerator_code, fallback_to_default=False)
    source_param = _resolve_source_param(request.query_params.get("source"), allow_none=True)

    range_param = request.query_params.get("range")
    start_raw = request.query_params.get("start")
    end_raw = request.query_params.get("end")
    order_param = (request.query_params.get("order") or "asc").lower()

    if order_param not in ("asc", "desc"):
        raise ValidationError({"order": "Valeurs autorisées : asc, desc."})

    if range_param is not None:
        range_param = range_param.strip().lower()
        if range_param not in (*RANGE_DELTAS.keys(), "all"):
            raise ValidationError(
                {"range": "Valeurs autorisées : 1h, 6h, 24h, 7d, 30d, all."}
            )
    else:
        range_param = default_range

    start_dt = (
        _parse_datetime_param(start_raw.strip(), "start", end_of_day=False)
        if start_raw
        else None
    )
    end_dt = (
        _parse_datetime_param(end_raw.strip(), "end", end_of_day=True)
        if end_raw
        else None
    )

    if start_dt and end_dt and start_dt > end_dt:
        raise ValidationError(
            {"start": "La date de début doit être antérieure ou égale à la date de fin."}
        )

    queryset = Measurement.objects.select_related("refrigerator", "sensor")
    if refrigerator is not None:
        queryset = queryset.filter(refrigerator=refrigerator)
    if source_param is not None:
        queryset = queryset.filter(source=source_param)

    if start_dt or end_dt:
        if start_dt:
            queryset = queryset.filter(recorded_at__gte=start_dt)
        if end_dt:
            queryset = queryset.filter(recorded_at__lte=end_dt)
    elif range_param != "all":
        ref_time = timezone.now()
        if source_param == SourceChoices.SIMULATION:
            latest_sim = queryset.order_by("-recorded_at", "-id").values_list(
                "recorded_at", flat=True
            ).first()
            if latest_sim is not None:
                ref_time = latest_sim
        since = ref_time - RANGE_DELTAS[range_param]
        queryset = queryset.filter(recorded_at__gte=since)

    if order_param == "desc":
        queryset = queryset.order_by("-recorded_at", "-id")
    else:
        queryset = queryset.order_by("recorded_at", "id")

    return queryset, refrigerator, range_param, order_param


def _parse_limit_param(request, default_limit=None):
    raw_limit = request.query_params.get("limit")
    if raw_limit is None:
        return default_limit
    try:
        limit = int(raw_limit)
    except ValueError as exc:
        raise ValidationError({"limit": "Le paramètre 'limit' doit être un entier positif."}) from exc
    if limit <= 0 or limit > MAX_MEASUREMENTS_LIMIT:
        raise ValidationError(
            {"limit": f"Le paramètre 'limit' doit être compris entre 1 et {MAX_MEASUREMENTS_LIMIT}."}
        )
    return limit


def _build_chart_stats(measurements):
    if not measurements:
        return {
            "min_temp": None,
            "avg_temp": None,
            "max_temp": None,
            "min_humidity": None,
            "avg_humidity": None,
            "max_humidity": None,
        }
    temps = [m.temperature for m in measurements]
    hums = [m.humidity for m in measurements]
    return {
        "min_temp": round(min(temps), 2),
        "avg_temp": round(sum(temps) / len(temps), 2),
        "max_temp": round(max(temps), 2),
        "min_humidity": round(min(hums), 2),
        "avg_humidity": round(sum(hums) / len(hums), 2),
        "max_humidity": round(max(hums), 2),
    }


def _build_chart_payload(measurements, refrigerator, range_value):
    return {
        "range": range_value,
        "min_temp": refrigerator.min_temp if refrigerator else None,
        "max_temp": refrigerator.max_temp if refrigerator else None,
        "timestamps": [m.recorded_at.isoformat() for m in measurements],
        "temperatures": [m.temperature for m in measurements],
        "humidities": [m.humidity for m in measurements],
        "stats": _build_chart_stats(measurements),
    }


def _sanitize_csv_text(value):
    text = "" if value is None else str(value)
    if text.startswith(("=", "+", "-", "@")):
        return f"'{text}"
    return text


@api_view(["GET"])
def Dlist(request):
    all_data = Measurement.objects.all().order_by("id")
    data = DHT11serialize(all_data, many=True).data
    return Response({"data": data})


class Dhtviews(generics.CreateAPIView):
    queryset = Measurement.objects.all()
    serializer_class = DHT11serialize

    def perform_create(self, serializer):
        try:
            instance = ingest_measurement(
                temperature=serializer.validated_data["temperature"],
                humidity=serializer.validated_data["humidity"],
                device_uid=serializer.validated_data.get("device_uid"),
                allow_default_device=True,
            )
        except SensorNotFoundError as exc:
            raise NotFound(detail=str(exc)) from exc
        except InactiveEntityError as exc:
            raise ValidationError({exc.field: exc.message}) from exc

        serializer.instance = instance


def _extract_api_key(request):
    header_key = (request.headers.get("X-API-Key") or "").strip()
    if header_key:
        return header_key
    auth_header = (request.headers.get("Authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return ""


class SensorReleveAPIView(APIView):
    """Endpoint capteur protégé par clé API (POST /api/releves/)."""

    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        expected_key = (getattr(settings, "SENSOR_API_KEY", "") or "").strip()
        provided_key = _extract_api_key(request)
        if not expected_key or not provided_key or not hmac.compare_digest(
            provided_key, expected_key
        ):
            return Response(
                {"detail": "Clé API absente ou invalide."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        serializer = SensorReleveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            instance = ingest_measurement(
                temperature=serializer.validated_data["temperature"],
                humidity=serializer.validated_data["humidity"],
                device_uid=serializer.validated_data.get("device_uid"),
                allow_default_device=True,
                source=SourceChoices.REAL,
            )
        except SensorNotFoundError as exc:
            raise NotFound(detail=str(exc)) from exc
        except InactiveEntityError as exc:
            raise ValidationError({exc.field: exc.message}) from exc

        reglages = Reglages.get_solo()
        return Response(
            {
                "id": instance.pk,
                "temperature": instance.temperature,
                "humidity": instance.humidity,
                "date": instance.recorded_at.isoformat(),
                "source": instance.source,
                "periode": reglages.period_seconds,
            },
            status=status.HTTP_201_CREATED,
        )


class DashboardAPIView(APIView):
    """Synthèse temps réel du dashboard pour un réfrigérateur."""

    def get(self, request):
        refrigerators_qs = Refrigerator.objects.filter(is_active=True).order_by("id")
        refrigerators_data = RefrigeratorSummarySerializer(refrigerators_qs, many=True).data

        selected_code = request.query_params.get("refrigerator")
        refrigerator = _resolve_refrigerator(selected_code, fallback_to_default=True)

        range_param = (request.query_params.get("range") or "all").strip().lower()
        if range_param not in (*RANGE_DELTAS.keys(), "all"):
            raise ValidationError(
                {"range": "Valeurs autorisées : 1h, 6h, 24h, 7d, 30d, all."}
            )
        limit = _parse_limit_param(request, default_limit=DEFAULT_DASHBOARD_LIMIT)
        reglages_obj = Reglages.get_solo()
        reglages_data = ReglagesSerializer(reglages_obj).data

        explicit_source = _resolve_source_param(
            request.query_params.get("source"), allow_none=True
        )
        active_source = explicit_source or (
            SourceChoices.SIMULATION
            if reglages_obj.simulation_enabled
            else SourceChoices.REAL
        )

        if refrigerator is None:
            return Response(
                {
                    "refrigerator": None,
                    "refrigerators": refrigerators_data,
                    "source": active_source,
                    "latest_measurement": None,
                    "status": "NO_DATA",
                    "sensor_status": "OFFLINE",
                    "sensor_age_seconds": None,
                    "open_incident": None,
                    "chart": _build_chart_payload([], None, range_param),
                    "recent_measurements": [],
                    "prediction_15m": None,
                    "prediction_status": "UNAVAILABLE",
                    "prediction_alert": False,
                    "prediction_alert_message": "Prévision indisponible",
                    "reglages": reglages_data,
                }
            )

        latest = (
            Measurement.objects.filter(
                refrigerator=refrigerator,
                source=active_source,
            )
            .select_related("refrigerator", "sensor")
            .order_by("-recorded_at", "-id")
            .first()
        )
        open_incident = (
            Incident.objects.filter(
                refrigerator=refrigerator,
                source=active_source,
                status=Incident.Status.OPEN,
            )
            .prefetch_related("acknowledgments__user", "comments__user", "notifications")
            .first()
        )

        latest_data = None
        sensor_age_seconds = None
        sensor_status = "OFFLINE"
        if latest is not None:
            latest_data = {
                **MeasurementHistorySerializer(latest).data,
                "in_range": refrigerator.min_temp <= latest.temperature <= refrigerator.max_temp,
            }
            if active_source == SourceChoices.SIMULATION:
                ref_wall = reglages_obj.last_simulation_step_at or latest.recorded_at
                sensor_age_seconds = max(0, int((timezone.now() - ref_wall).total_seconds()))
                offline_limit = 2 * max(1, reglages_obj.simulation_interval_seconds)
            else:
                sensor_age_seconds = max(0, int((timezone.now() - latest.recorded_at).total_seconds()))
                offline_limit = 2 * max(1, reglages_obj.period_seconds)
            sensor_status = "ONLINE" if sensor_age_seconds <= offline_limit else "OFFLINE"

        if open_incident is not None:
            dashboard_status = "ALERT"
        elif latest_data is not None:
            dashboard_status = "NORMAL" if latest_data["in_range"] else "ALERT"
        else:
            dashboard_status = "NO_DATA"

        series_qs = Measurement.objects.filter(
            refrigerator=refrigerator,
            source=active_source,
        ).select_related("refrigerator", "sensor")
        if range_param != "all":
            ref_time = timezone.now()
            if active_source == SourceChoices.SIMULATION and latest is not None:
                ref_time = latest.recorded_at
            series_qs = series_qs.filter(
                recorded_at__gte=ref_time - RANGE_DELTAS[range_param]
            )

        recent_desc = list(series_qs.order_by("-recorded_at", "-id")[:limit])
        chart_measurements = list(reversed(recent_desc))
        prediction_15m = predict_temperature_15m(refrigerator, source=active_source)
        prediction_alert = False
        prediction_status = "UNAVAILABLE"
        prediction_alert_message = "Prévision indisponible"

        if latest_data is not None and not latest_data["in_range"]:
            prediction_status = "CURRENT_OUT_OF_RANGE"
            prediction_alert = True
            prediction_alert_message = (
                "Température déjà hors plage. Vérifier le réfrigérateur."
            )
        elif prediction_15m is not None:
            if (
                prediction_15m < refrigerator.min_temp
                or prediction_15m > refrigerator.max_temp
            ):
                prediction_status = "PREDICTION_ALERT"
                prediction_alert = True
                prediction_alert_message = "Alerte préventive · Vérifier le frigo"
            else:
                prediction_status = "PREDICTION_OK"
                prediction_alert = False
                prediction_alert_message = "Prévision dans la plage"

        return Response(
            {
                "refrigerator": RefrigeratorSummarySerializer(refrigerator).data,
                "refrigerators": refrigerators_data,
                "source": active_source,
                "latest_measurement": latest_data,
                "status": dashboard_status,
                "sensor_status": sensor_status,
                "sensor_age_seconds": sensor_age_seconds,
                "open_incident": (
                    OpenIncidentSummarySerializer(open_incident).data
                    if open_incident is not None
                    else None
                ),
                "chart": _build_chart_payload(chart_measurements, refrigerator, range_param),
                "recent_measurements": MeasurementHistorySerializer(
                    recent_desc, many=True
                ).data,
                "prediction_15m": prediction_15m,
                "prediction_status": prediction_status,
                "prediction_alert": prediction_alert,
                "prediction_alert_message": prediction_alert_message,
                "reglages": reglages_data,
            }
        )


class MeasurementListAPIView(APIView):
    """Historique filtrable des mesures adapté aux tableaux et graphiques ECharts."""

    def get(self, request):
        queryset, refrigerator, range_param, order_param = _filter_measurements(
            request, default_range="all"
        )
        limit = _parse_limit_param(request, default_limit=None)

        if limit is not None:
            if order_param == "asc":
                latest_subset = list(queryset.order_by("-recorded_at", "-id")[:limit])
                measurements = list(reversed(latest_subset))
            else:
                measurements = list(queryset[:limit])
        else:
            measurements = list(queryset)

        chart_measurements = (
            list(reversed(measurements)) if order_param == "desc" else measurements
        )

        return Response(
            {
                "count": len(measurements),
                "refrigerator": (
                    RefrigeratorSummarySerializer(refrigerator).data
                    if refrigerator is not None
                    else None
                ),
                "chart": _build_chart_payload(chart_measurements, refrigerator, range_param),
                "results": MeasurementHistorySerializer(measurements, many=True).data,
            }
        )


class MeasurementExportCSVView(APIView):
    """Export CSV des mesures filtrées selon les mêmes critères que l'historique."""

    def get(self, request):
        queryset, refrigerator, _, _ = _filter_measurements(request, default_range="all")
        limit = _parse_limit_param(request, default_limit=None)
        if limit is not None:
            queryset = queryset[:limit]

        filename_suffix = refrigerator.code if refrigerator is not None else "all"
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = (
            f'attachment; filename="measurements_{filename_suffix}.csv"'
        )
        response.write("\ufeff")

        writer = csv.writer(response)
        writer.writerow(
            [
                "id",
                "refrigerator_code",
                "refrigerator_name",
                "sensor_uid",
                "temperature",
                "humidity",
                "recorded_at",
            ]
        )
        for m in queryset.iterator():
            writer.writerow(
                [
                    m.id,
                    _sanitize_csv_text(m.refrigerator.code),
                    _sanitize_csv_text(m.refrigerator.name),
                    _sanitize_csv_text(m.sensor.device_uid if m.sensor else ""),
                    m.temperature,
                    m.humidity,
                    m.recorded_at.isoformat(),
                ]
            )
        return response


def _resolve_user_role(user):
    return resolve_user_role(user)


class LoginAPIView(APIView):
    """Authentifie un opérateur via la session Django standard."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user = authenticate(
            request,
            username=serializer.validated_data["username"],
            password=serializer.validated_data["password"],
        )
        if user is None or not user.is_active:
            return Response(
                {"detail": "Identifiant ou mot de passe invalide."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        login(request, user)
        return Response(
            {
                "authenticated": True,
                "username": user.username,
                "role": _resolve_user_role(user),
            },
            status=status.HTTP_200_OK,
        )


class LogoutAPIView(APIView):
    """Déconnecte la session Django active."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [AllowAny]

    def post(self, request):
        logout(request)
        return Response(
            {"authenticated": False, "detail": "Déconnexion réussie."},
            status=status.HTTP_200_OK,
        )


class CurrentUserAPIView(APIView):
    """Retourne l'état d'authentification de la session courante."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [AllowAny]

    def get(self, request):
        if not request.user.is_authenticated:
            return Response({"authenticated": False, "username": None, "role": None})
        return Response(
            {
                "authenticated": True,
                "username": request.user.username,
                "role": _resolve_user_role(request.user),
            }
        )


class IncidentAckAPIView(APIView):
    """Enregistre un ACK opérateur sur un incident OPEN sans le fermer."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        incident = Incident.objects.filter(pk=pk).first()
        if incident is None:
            raise NotFound(detail="Incident introuvable.")
        if incident.status != Incident.Status.OPEN:
            raise ValidationError(
                {"status": "Seul un incident OPEN peut être acquitté."}
            )

        serializer = AcknowledgmentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        role = _resolve_user_role(request.user)
        requested_role = (request.data.get("role") or "").strip().upper()
        if requested_role and requested_role != role:
            raise PermissionDenied(
                detail="Vous ne pouvez confirmer la réception que pour votre propre rôle."
            )

        if Acknowledgment.objects.filter(incident=incident, role_at_ack=role).exists():
            raise ValidationError(
                {"role": f"Le rôle {role} a déjà confirmé la réception pour cet incident."}
            )

        with transaction.atomic():
            try:
                ack = Acknowledgment.objects.create(
                    incident=incident,
                    user=request.user,
                    role_at_ack=role,
                    note=serializer.validated_data["note"],
                )
            except IntegrityError as exc:
                raise ValidationError(
                    {"role": f"Le rôle {role} a déjà confirmé la réception pour cet incident."}
                ) from exc
            Incident.objects.filter(pk=incident.pk, is_acknowledged=False).update(
                is_acknowledged=True
            )

        incident.refresh_from_db()
        return Response(
            {
                **AcknowledgmentSerializer(ack).data,
                "incident_status": incident.status,
                "is_acknowledged": incident.is_acknowledged,
            },
            status=status.HTTP_201_CREATED,
        )


class IncidentCommentAPIView(APIView):
    """Ajoute un commentaire horodaté d'un opérateur authentifié sur un incident."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        incident = Incident.objects.filter(pk=pk).first()
        if incident is None:
            raise NotFound(detail="Incident introuvable.")

        serializer = CommentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        comment = Comment.objects.create(
            incident=incident,
            user=request.user,
            content=serializer.validated_data["content"],
        )
        return Response(
            CommentSerializer(comment).data,
            status=status.HTTP_201_CREATED,
        )


class IncidentArchiveAPIView(APIView):
    """Archive un incident CLOSED vers ARCHIVED sans supprimer l'historique."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        incident = Incident.objects.filter(pk=pk).first()
        if incident is None:
            raise NotFound(detail="Incident introuvable.")
        if incident.status != Incident.Status.CLOSED:
            raise ValidationError(
                {"status": "Seul un incident CLOSED peut être archivé."}
            )

        archived_at = timezone.now()
        if incident.closed_at and archived_at < incident.closed_at:
            archived_at = incident.closed_at

        updated = Incident.objects.filter(
            pk=incident.pk,
            status=Incident.Status.CLOSED,
        ).update(
            status=Incident.Status.ARCHIVED,
            archived_at=archived_at,
            archived_by=request.user,
        )
        if updated == 0:
            raise ValidationError(
                {"status": "Seul un incident CLOSED peut être archivé."}
            )

        incident.refresh_from_db()
        return Response(
            ArchivedIncidentSerializer(incident).data,
            status=status.HTTP_200_OK,
        )


class IncidentListAPIView(APIView):
    """Liste filtrable des incidents avec leurs ACK et commentaires."""

    def get(self, request):
        refrigerator_code = request.query_params.get("refrigerator")
        refrigerator = _resolve_refrigerator(
            refrigerator_code, fallback_to_default=False
        )
        source_param = _resolve_source_param(
            request.query_params.get("source"), allow_none=True
        )
        status_param = request.query_params.get("status")
        if status_param is not None:
            status_param = status_param.strip().upper()
            valid_statuses = {c[0] for c in Incident.Status.choices} | {"CLOSED_ALL"}
            if status_param not in valid_statuses:
                raise ValidationError(
                    {"status": "Valeurs autorisées : OPEN, CLOSED, ARCHIVED, CLOSED_ALL."}
                )

        base_qs = (
            Incident.objects.select_related("refrigerator", "archived_by")
            .prefetch_related("acknowledgments__user", "comments__user", "notifications")
            .order_by("-opened_at", "-id")
        )
        if refrigerator is not None:
            base_qs = base_qs.filter(refrigerator=refrigerator)
        if source_param is not None:
            base_qs = base_qs.filter(source=source_param)

        open_count = base_qs.filter(status=Incident.Status.OPEN).count()
        closed_count = base_qs.filter(status=Incident.Status.CLOSED).count()
        archived_count = base_qs.filter(status=Incident.Status.ARCHIVED).count()

        queryset = base_qs
        if status_param == "CLOSED_ALL":
            queryset = queryset.filter(
                status__in=[Incident.Status.CLOSED, Incident.Status.ARCHIVED]
            )
        elif status_param:
            queryset = queryset.filter(status=status_param)

        limit = _parse_limit_param(request, default_limit=50)
        incidents = list(queryset[:limit])
        return Response(
            {
                "count": len(incidents),
                "counts": {
                    "open": open_count,
                    "closed": closed_count,
                    "archived": archived_count,
                    "closed_total": closed_count + archived_count,
                    "total": open_count + closed_count + archived_count,
                },
                "results": IncidentDetailSerializer(incidents, many=True).data,
            }
        )


class ReglagesAPIView(APIView):
    """Lecture et mise à jour des réglages globaux et du mode simulation."""

    authentication_classes = [SessionAuthentication]

    def get_permissions(self):
        if self.request.method == "GET":
            return [AllowAny()]
        return [IsAuthenticated()]

    def get(self, request):
        return Response(ReglagesSerializer(Reglages.get_solo()).data)

    def _update(self, request, *, partial):
        reglages = Reglages.get_solo()
        serializer = ReglagesSerializer(reglages, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        obj = serializer.save()
        if "min_temp" in serializer.validated_data or "max_temp" in serializer.validated_data:
            Refrigerator.objects.filter(is_active=True).update(
                min_temp=obj.min_temp,
                max_temp=obj.max_temp,
            )
        return Response(ReglagesSerializer(obj).data, status=status.HTTP_200_OK)

    def patch(self, request):
        return self._update(request, partial=True)

    def post(self, request):
        return self._update(request, partial=True)


class SimulationStepAPIView(APIView):
    """Génère immédiatement un relevé simulé (représentant +period_seconds)."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        refrigerator_code = request.data.get("refrigerator")
        scenario = request.data.get("scenario", "auto")
        auto_mode = bool(request.data.get("auto", False))
        refrigerator = _resolve_refrigerator(refrigerator_code, fallback_to_default=True)
        try:
            measurement, created = generate_simulated_measurement(
                refrigerator=refrigerator,
                scenario=scenario,
                enforce_interval=auto_mode,
                return_status=True,
            )
        except SensorNotFoundError as exc:
            raise NotFound(detail=str(exc)) from exc
        except InactiveEntityError as exc:
            raise ValidationError({exc.field: exc.message}) from exc

        payload = (
            MeasurementHistorySerializer(measurement).data
            if measurement is not None
            else {}
        )
        payload["created"] = created
        return Response(
            payload,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )
