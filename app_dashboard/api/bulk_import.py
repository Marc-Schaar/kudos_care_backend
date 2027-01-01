"""
Viele alte Fahrten auf einmal mitbringen: ein ganzes Archiv von Garmin oder Strava, oder ein
Ordner voller Dateien.

Die App liest das Archiv selbst und schickt die Radfahrten einzeln an `activities/import/`,
mit `bulk=true`. Anders als bei einer einzelnen Fahrt wird dabei nur gespeichert. Wetter und
Verschleiß kommen danach einmal für alle: je Fahrt gerechnet hieße das bei 500 Fahrten, 500
Mal den Verschleiß über alle Fahrten des Rads zu rechnen.

Wann „danach“ ist, sagt niemand ausdrücklich; die App kann jederzeit zugehen. Jede Fahrt
bestellt deshalb einen Abschluss in `SETTLE_AFTER_S`, und nur der letzte tut etwas.
"""

import uuid
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
from math import ceil

from django.db import transaction

from app_auth.models import Profile

from ..models import AUTOMATIC_SOURCES, Ride, RideSource
from .ride_matching import (
    LONGEST_RIDE,
    START_TOLERANCE,
    same_distance,
    shared_time,
)

SETTLE_AFTER_S = 45
#: Läuft das Nachholen von Wetter schon, sieht es die neuen Fahrten nicht: später nochmal.
WAIT_FOR_WEATHER_S = 10 * 60

#: So viele Messpunkte einer alten Fahrt bleiben in der Datenbank. Bei drei Stunden ist das
#: alle fünf Sekunden einer, genug für Wind, Regen und Verschleiß. Die Datei bleibt ganz.
MAX_STREAM_POINTS = 2000


def thin(stream_data: dict | None) -> dict | None:
    """Gleichmäßig ausgedünnt, alle Reihen an denselben Stellen, der letzte Punkt bleibt."""
    if not stream_data:
        return stream_data
    count = len(stream_data["time"]["data"])
    if count <= MAX_STREAM_POINTS:
        return stream_data
    step = ceil(count / (MAX_STREAM_POINTS - 1))
    keep = [*range(0, count - 1, step), count - 1]
    return {
        key: {
            "data": (
                [stream["data"][i] for i in keep]
                if len(stream["data"]) == count
                else stream["data"]
            )
        }
        for key, stream in stream_data.items()
    }


def settle_later(profile: Profile, ride: Ride) -> None:
    from .tasks import settle_bulk_import

    transaction.on_commit(
        lambda: settle_bulk_import.apply_async(
            (profile.pk, ride.pk), countdown=SETTLE_AFTER_S
        )
    )


def settle(profile_id: int, ride_id: int) -> str:
    """Rechnet die Räder neu und holt das Wetter, sobald nach `ride_id` nichts mehr kam."""
    from app_maintenance.api.tasks import recompute_weather_wear_for_bike
    from app_maintenance.models import Bike

    from .weather_backfill import rides_without_weather, start_weather_backfill

    profile = Profile.objects.filter(pk=profile_id).first()
    if profile is None:
        return "kein Konto"
    newer = Ride.objects.filter(
        athlete_id=profile_id,
        source__in=[RideSource.FILE, *AUTOMATIC_SOURCES],
        pk__gt=ride_id,
    )
    if newer.exists():
        return "überholt"
    bikes = Bike.objects.filter(athlete_id=profile_id, rides__isnull=False)
    for bike_id in bikes.values_list("pk", flat=True).distinct():
        recompute_weather_wear_for_bike.delay(bike_id)
    if start_weather_backfill(profile):
        return "fertig"
    if profile.weather_consent_at and rides_without_weather(profile_id).exists():
        return "wetter läuft noch"
    return "fertig"


def already_here(profile: Profile, found: list[dict]) -> list[uuid.UUID]:
    """
    Welche der gefundenen Fahrten gibt es schon? Nach `external_id` und sonst wie
    `ride_matching.find_matching_ride()` nach Start und Strecke, aber in einem Rutsch. Mit
    `elapsed_s` (Gesundheitsdaten) zählt auch eine Fahrt, die in dieser Zeit schon lief.

    Fahrten von vor `start_date_utc` kennen nur die Ortszeit und fallen hier durch; der
    Import selbst erkennt sie.
    """
    window = Ride.objects.filter(athlete=profile)
    ids = set(
        window.filter(
            external_id__in=[item["external_id"] for item in found]
        ).values_list("external_id", flat=True)
    )
    first = min(item["start"] for item in found)
    last = max(_end(item) for item in found)
    stored = list(
        window.filter(
            start_date_utc__gt=first - LONGEST_RIDE,
            start_date_utc__lte=last + START_TOLERANCE,
        )
        .order_by("start_date_utc")
        .values_list("start_date_utc", "elapsed_time", "distance")
    )
    starts = [start for start, _, _ in stored]

    def between(earliest: datetime, latest: datetime):
        return stored[bisect_left(starts, earliest) : bisect_right(starts, latest)]

    def matches(item: dict) -> bool:
        start, seconds = item["start"], item.get("elapsed_s")
        if any(
            same_distance(distance, item.get("distance_m"))
            for _, _, distance in between(
                start - START_TOLERANCE, start + START_TOLERANCE
            )
        ):
            return True
        return bool(seconds) and any(
            shared_time(start, seconds, other, elapsed or 0)
            for other, elapsed, _ in between(start - LONGEST_RIDE, _end(item))
        )

    return [
        item["external_id"]
        for item in found
        if item["external_id"] in ids or matches(item)
    ]


def _end(item: dict) -> datetime:
    return item["start"] + timedelta(seconds=item.get("elapsed_s") or 0)
