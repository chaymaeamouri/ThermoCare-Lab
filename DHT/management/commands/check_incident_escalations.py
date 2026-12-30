import logging
from django.core.management.base import BaseCommand
from DHT.models import Incident
from DHT.notifications import ensure_role_groups, process_incident_escalations

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Vérifie les incidents OPEN et déclenche les notifications d'escalade dues."

    def handle(self, *args, **options):
        ensure_role_groups()
        open_incidents = (
            Incident.objects.select_related("refrigerator")
            .filter(status=Incident.Status.OPEN)
            .order_by("id")
        )

        checked = 0
        sent_total = 0
        errors = 0

        for incident in open_incidents:
            checked += 1
            try:
                sent_total += process_incident_escalations(incident)
            except Exception as exc:
                errors += 1
                logger.exception(
                    "Erreur lors de la vérification de l'incident #%s",
                    incident.pk,
                )
                self.stderr.write(
                    f"Erreur incident #{incident.pk}: {type(exc).__name__}"
                )

        self.stdout.write(
            f"Incidents vérifiés={checked}, notifications envoyées={sent_total}, erreurs={errors}"
        )
