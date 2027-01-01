"""
Die eine Frage, die der Rest der App stellt: hat dieses Profil Pro?

Solange `settings.BILLING_ENFORCED` aus ist, hat jeder Pro — die Sperren sind gebaut,
greifen aber erst, wenn der Verkauf startet. So lässt sich alles deployen und testen,
ohne dass bestehenden Nutzern etwas wegfällt.
"""

from __future__ import annotations

from django.conf import settings
from django.utils.translation import gettext_lazy
from rest_framework import status
from rest_framework.permissions import BasePermission
from rest_framework.response import Response

from app_auth.models import Profile
from app_auth.profiles import profile_or_none

from .models import Entitlement

PRO_REQUIRED_CODE = "pro_required"
PRO_REQUIRED_MESSAGE = gettext_lazy("Das gehört zu Kudos Pro.")


def billing_enforced() -> bool:
    return bool(getattr(settings, "BILLING_ENFORCED", False))


def current_entitlement(profile: Profile) -> Entitlement | None:
    """Das am längsten laufende gültige Entitlement (unbefristet zuerst)."""
    valid = list(Entitlement.objects.valid().filter(profile=profile))
    if not valid:
        return None
    return max(valid, key=lambda e: (e.expires_at is None, e.expires_at))


def has_pro(profile: Profile | None) -> bool:
    if not billing_enforced():
        return True
    if profile is None:
        return False
    return Entitlement.objects.valid().filter(profile=profile).exists()


def pro_required_response() -> Response:
    return Response(
        {"error": PRO_REQUIRED_MESSAGE, "code": PRO_REQUIRED_CODE},
        status=status.HTTP_403_FORBIDDEN,
    )


class HasPro(BasePermission):
    """Für ganze Views. Antwortet mit 403 `pro_required`."""

    message = {"error": PRO_REQUIRED_MESSAGE, "code": PRO_REQUIRED_CODE}

    def has_permission(self, request, view) -> bool:
        if not billing_enforced():
            return True
        if not request.user or not request.user.is_authenticated:
            return False
        return has_pro(profile_or_none(request))
