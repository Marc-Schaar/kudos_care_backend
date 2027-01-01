"""
Einwilligungen: Weitergabe von Nutzerdaten an Dritte und Auswertung für alle.

Stravas API Agreement verbietet, Daten eines Nutzers ohne ausdrückliche Einwilligung an
Dritte zu geben. Betroffen sind drei Dinge, die sich getrennt schalten lassen:

- Wetter: Startkoordinaten und Datum jeder Fahrt gehen an Open-Meteo.
- Regen entlang der Strecke: zusätzlich auf rund 1 km gerundete Streckenpunkte an Open-Meteo.
  Baut auf der Wetter-Einwilligung auf und endet mit ihr. Eine GPS-Strecke verrät mehr als ein
  Startpunkt, deshalb gilt die Wetter-Einwilligung allein dafür nicht.
- KI: Fahrtname, Datum, Kennzahlen, Rad- und Teilenamen gehen an Gemini oder Groq.

Eine vierte betrifft keine Dritten: Mit `calibration_consent_at` dürfen Prüfungen und
Fahrten in die Kalibrierung der Verschleiß-Rechnung eingehen (`calibrate_wear`), die für
alle Nutzer gilt. Nichts davon verlässt den Server.

Die Prüfung gehört direkt vor den Aufruf des Anbieters, nicht an den Anfang der View: eine
gecachte Antwort überträgt nichts neu und bleibt deshalb auch ohne Einwilligung lesbar.
"""

from django.utils.translation import gettext as _
from rest_framework import status
from rest_framework.response import Response

from app_auth.models import Profile

AI_CONSENT_REQUIRED_CODE = "ai_consent_required"


def ai_consent_required_response() -> Response:
    return Response(
        {
            "error": _("Für KI-Texte brauchen wir erst deine Einwilligung."),
            "code": AI_CONSENT_REQUIRED_CODE,
        },
        status=status.HTTP_403_FORBIDDEN,
    )


def has_ai_consent(profile: Profile) -> bool:
    return profile.ai_consent_at is not None


def has_weather_consent(profile: Profile) -> bool:
    return profile.weather_consent_at is not None


def has_route_weather_consent(profile: Profile) -> bool:
    return has_weather_consent(profile) and (
        profile.route_weather_consent_at is not None
    )


def has_calibration_consent(profile: Profile) -> bool:
    return profile.calibration_consent_at is not None
