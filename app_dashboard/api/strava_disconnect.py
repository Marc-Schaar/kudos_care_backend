"""
Strava trennen: über die API bezogene Daten löschen, den Verschleiß-Stand behalten.

Stravas API Policy verlangt, beim Trennen alle über die API bezogenen Daten zu löschen
(und das schriftlich zu bestätigen). Das sind die Fahrten mit `source=strava`. Was der
Nutzer selbst erfasst hat — im Radcomputer, als Datei, von Hand — bleibt, auch wenn es
inzwischen auf Strava liegt; nur die Verknüpfung entfällt. Wie die km der Teile das
Löschen überstehen, steht in `ride_removal.py`.
"""

import logging
from dataclasses import dataclass

import requests
from django.db import transaction

from app_auth.models import Profile, StravaConnection
from app_maintenance.models import Bike

from ..models import Ride, RideSource, StravaUpload
from .ride_removal import remove_rides

logger = logging.getLogger("my_app_debug")

STRAVA_DEAUTHORIZE_URL = "https://www.strava.com/oauth/deauthorize"


@dataclass
class DisconnectResult:
    deleted_rides: int
    kept_rides: int


def disconnect_strava(
    profile: Profile, *, revoke_at_strava: bool = True
) -> DisconnectResult:
    """
    Trennt Strava vom Konto. `revoke_at_strava=False`, wenn Strava selbst die Trennung
    gemeldet hat (Webhook nach Widerruf) — dann ist dort nichts mehr zu widerrufen.
    """
    connection = StravaConnection.objects.filter(profile=profile).first()
    if connection is not None and revoke_at_strava:
        _revoke(connection)

    with transaction.atomic():
        deleted = remove_rides(profile, RideSource.STRAVA)
        kept = Ride.objects.filter(athlete=profile, strava_id__isnull=False).update(
            strava_id=None
        )
        StravaUpload.objects.filter(ride__athlete=profile).delete()
        Bike.objects.filter(athlete=profile).update(strava_bike_id=None)
        StravaConnection.objects.filter(profile=profile).delete()

    logger.info(
        "Strava von Profil %s getrennt: %s Fahrten gelöscht, %s entknüpft.",
        profile.pk,
        deleted,
        kept,
    )
    return DisconnectResult(deleted_rides=deleted, kept_rides=kept)


def _revoke(connection: StravaConnection) -> None:
    """Widerruft den Zugriff auch bei Strava — sonst stünde die App dort weiter als erlaubt."""
    try:
        requests.post(
            STRAVA_DEAUTHORIZE_URL,
            data={"access_token": connection.access_token},
            timeout=10,
        )
    except requests.RequestException:
        # Lokal wird trotzdem getrennt; die Tokens sind danach weg.
        logger.warning(
            "Strava-Widerruf für Profil %s fehlgeschlagen.", connection.profile_id
        )
