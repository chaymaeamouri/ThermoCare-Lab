from django.contrib.auth import authenticate, login
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import ensure_csrf_cookie
from .models import Operateur, RoleChoices
from .notifications import resolve_user_role


def _get_safe_redirect_target(request, fallback="dashboard"):
    next_url = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url
    return fallback


def _has_explicit_operator_role(user):
    return (
        Operateur.objects.filter(user=user).exists()
        or user.groups.filter(
            name__in=(RoleChoices.TECHNICIAN, RoleChoices.MANAGER, RoleChoices.CEO)
        ).exists()
    )


def _get_default_login_target(user):
    if (
        getattr(user, "is_superuser", False) or getattr(user, "is_staff", False)
    ) and not _has_explicit_operator_role(user):
        return "admin:index"
    return "dashboard"


def _build_user_context(user):
    role_code = resolve_user_role(user)
    role_labels = {
        "TECHNICIAN": "Technicien",
        "MANAGER": "Manager",
        "CEO": "CEO",
    }
    if getattr(user, "is_superuser", False) and not _has_explicit_operator_role(user):
        role_label = "Administrateur"
    else:
        role_label = role_labels.get(role_code, role_code)
    username = (user.username or "U").strip()
    return {
        "user_role_code": role_code,
        "user_role_label": role_label,
        "user_initial": username[:1].upper(),
    }


@ensure_csrf_cookie
def login_view(request):
    """Affiche et traite la page de connexion dédiée aux opérateurs."""
    if request.user.is_authenticated:
        return redirect(
            _get_safe_redirect_target(
                request,
                fallback=_get_default_login_target(request.user),
            )
        )

    error = ""
    username = ""
    next_url = (request.GET.get("next") or request.POST.get("next") or "").strip()

    if request.method == "POST":
        username = (request.POST.get("username") or "").strip()
        password = request.POST.get("password") or ""
        user = authenticate(request, username=username, password=password)
        if user is not None and user.is_active:
            login(request, user)
            return redirect(
                _get_safe_redirect_target(
                    request,
                    fallback=_get_default_login_target(user),
                )
            )
        error = "Identifiant ou mot de passe invalide."

    return render(
        request,
        "DHT/login.html",
        {
            "error": error,
            "username": username,
            "next": next_url,
        },
    )


@login_required(login_url="login")
@ensure_csrf_cookie
def dashboard_view(request):
    """Affiche la page Suivi ThermoCare Lab (accès authentifié)."""
    context = {
        **_build_user_context(request.user),
        "active_page": "suivi",
    }
    return render(request, "DHT/dashboard.html", context)


@login_required(login_url="login")
@ensure_csrf_cookie
def archivage_view(request):
    """Affiche la page dédiée d'archivage et de consultation des incidents."""
    context = {
        **_build_user_context(request.user),
        "active_page": "archivage",
    }
    return render(request, "DHT/archivage.html", context)
