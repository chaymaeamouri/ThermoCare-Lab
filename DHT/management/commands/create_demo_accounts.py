import os
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand, CommandError
from DHT.models import Operateur, RoleChoices
from DHT.notifications import ensure_role_groups


class Command(BaseCommand):
    help = "Crée ou met à jour les 3 comptes de démonstration (Technicien, Manager, CEO) depuis .env."

    def handle(self, *args, **options):
        ensure_role_groups()
        User = get_user_model()

        specs = [
            (
                "technicien",
                RoleChoices.TECHNICIAN,
                "DEMO_TECHNICIAN_PASSWORD",
                getattr(settings, "EMAIL_TECHNICIAN", "") or "technicien@cryoguard.local",
                getattr(settings, "TELEGRAM_TECHNICIAN_CHAT_ID", "") or "",
            ),
            (
                "manager",
                RoleChoices.MANAGER,
                "DEMO_MANAGER_PASSWORD",
                getattr(settings, "EMAIL_MANAGER", "") or "manager@cryoguard.local",
                getattr(settings, "TELEGRAM_MANAGER_CHAT_ID", "") or "",
            ),
            (
                "ceo",
                RoleChoices.CEO,
                "DEMO_CEO_PASSWORD",
                getattr(settings, "EMAIL_CEO", "") or "ceo@cryoguard.local",
                getattr(settings, "TELEGRAM_CEO_CHAT_ID", "") or "",
            ),
        ]

        missing_vars = [
            env_key for _, _, env_key, _, _ in specs if not (os.environ.get(env_key) or "").strip()
        ]
        if missing_vars:
            raise CommandError(
                "Variables d'environnement manquantes dans .env : "
                + ", ".join(missing_vars)
            )

        for username, role, env_key, email, tg_chat_id in specs:
            password = os.environ[env_key].strip()
            user, _ = User.objects.get_or_create(
                username=username,
                defaults={"email": email, "is_active": True},
            )
            user.email = email
            user.is_active = True
            user.set_password(password)
            user.save()

            group = Group.objects.get(name=role)
            user.groups.set([group])

            Operateur.objects.update_or_create(
                user=user,
                defaults={
                    "role": role,
                    "email": email,
                    "telegram_chat_id": tg_chat_id,
                },
            )
            self.stdout.write(f"Compte démo prêt : {username} ({role})")
