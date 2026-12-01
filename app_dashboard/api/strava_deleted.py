"""
Eine Aktivität ist bei Strava nicht mehr da: hier ebenfalls entfernen.

Stravas API Policy verlangt, auf Strava Gelöschtes binnen 48 Stunden zu entfernen
(§6.3) und Daten sofort zu löschen, sobald Strava sie nicht mehr liefert (§6.2).
Der Regelweg ist der Webhook (`aspect_type=delete`); dieselbe Funktion greift, wenn ein
Abruf ein 404 bekommt, etwa im Stream-Backfill.

Fahrten aus Strava werden gelöscht. Selbst erfasste Fahrten gehören dem Nutzer, nicht
Strava: auf Strava gelöscht heißt für sie nur „nicht mehr verknüpft“.
"""

from __future__ import annotations

from app_auth.models import Profile
from app_dashboard.models import Ride, RideSource


def forget_strava_activity(
    activity_id: int,
    *,
    profile: Profile | None = None,
    athlete_id: int | None = None,
) -> tuple[int, int]:
    """Gibt `(gelöscht, entknüpft)` zurück und rechnet betroffene Räder nach."""
    from app_maintenance.api.tasks import recompute_weather_wear_for_bike

    rides = Ride.objects.filter(strava_id=activity_id)
    if profile is not None:
        rides = rides.filter(athlete=profile)
    elif athlete_id is not None:
        rides = rides.filter(athlete__strava__athlete_id=athlete_id)
    else:
        raise ValueError("profile oder athlete_id angeben")

    bike_ids = set(
        rides.filter(source=RideSource.STRAVA)
        .exclude(bike__isnull=True)
        .values_list("bike_id", flat=True)
    )
    unlinked = rides.exclude(source=RideSource.STRAVA).update(strava_id=None)
    deleted, _ = rides.filter(source=RideSource.STRAVA).delete()

    # Die km stimmen von selbst, der Wetter-Verschleiß ist aber gespeichert.
    for bike_id in bike_ids:
        recompute_weather_wear_for_bike.delay(bike_id)
    return deleted, unlinked
