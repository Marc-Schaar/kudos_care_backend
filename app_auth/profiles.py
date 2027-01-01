"""
Das Profil zum eingeloggten Nutzer.

Bis zum Umbau auf `Profile` + `StravaConnection` stand die Strava-Athleten-Id in der
Session (`strava_athlete_id`) und jede View suchte das Profil darüber. Ohne Strava gibt
es diese Id nicht mehr; das Profil hängt 1:1 am Django-`User`, und den kennt die Session
ohnehin (`login()`).
"""

from functools import wraps

from django.http import Http404
from django.utils.translation import gettext as _
from rest_framework.exceptions import NotAuthenticated, PermissionDenied

from core.region import measured_in

from .models import Profile, StravaConnection

STRAVA_NOT_CONNECTED_CODE = "strava_not_connected"


def profile_or_none(request) -> Profile | None:
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return None
    return Profile.objects.select_related("strava").filter(user=user).first()


def profile_for(request) -> Profile:
    """Das Profil oder 401 (nicht eingeloggt) bzw. 404 (User ohne Profil, z. B. Admin)."""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        raise NotAuthenticated()
    profile = profile_or_none(request)
    if profile is None:
        raise Http404("Kein Profil zu diesem Nutzer.")
    return profile


def in_own_units(view):
    """
    Für View-Methoden, deren Antwort Maße im Text nennt (KI-Texte): rechnet in den
    Einheiten des Kontos. Die Sprache hat `LocaleMiddleware` da schon gesetzt.
    """

    @wraps(view)
    def measured(self, request, *args, **kwargs):
        with measured_in(profile_for(request).units):
            return view(self, request, *args, **kwargs)

    return measured


class StravaNotConnectedError(PermissionDenied):
    """403 mit `code=strava_not_connected` — der Client bietet dann „Strava verbinden" an."""

    def __init__(self):
        super().__init__(
            {
                "error": _("Strava ist nicht verbunden."),
                "code": STRAVA_NOT_CONNECTED_CODE,
            }
        )


def strava_connection_for(request) -> StravaConnection:
    """Die Strava-Verbindung des eingeloggten Nutzers, sonst 403 `strava_not_connected`."""
    connection = profile_for(request).strava_connection
    if connection is None:
        raise StravaNotConnectedError()
    return connection
