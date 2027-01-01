"""
Wetter für Fahrten nachholen, die vor der Einwilligung entstanden sind.

Gefragt wird nach dem Wetter erst, wenn die erste Fahrt da ist (Karte auf der Startseite).
Ohne dieses Nachholen bliebe der erste Strava-Import dauerhaft ohne Wetter und sein
Verschleiß zu niedrig.

Gearbeitet wird in Häppchen, die sich selbst weiterreichen: ein Lauf über tausend Fahrten
hielte sonst einen Worker eine halbe Stunde fest und liefe ins Zeitlimit. Zwischen den
Fahrten liegt eine Pause, wegen der Limits von Open-Meteo.

Je Konto läuft höchstens eine Kette (`Profile.weather_backfill_at`, zugleich
Lebenszeichen). Die Einwilligung wird **vor jeder Fahrt** neu gelesen: ein Widerruf während
des Laufs stoppt ihn, bevor der nächste Startpunkt den Server verlässt.
"""

import logging
import time
from datetime import timedelta

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from app_auth.models import Profile

from ..models import Ride, RideStream

logger = logging.getLogger("my_app_debug")

BATCH_SIZE = 25
PAUSE_S = 0.5
#: So viele Fahrten in Folge ohne Antwort heißen: Open-Meteo ist weg, nicht die Fahrt.
MAX_MISSES = 3
RETRY_COUNTDOWN_S = 15 * 60
MAX_ATTEMPTS = 4
#: Älter als das ist eine Kette abgerissen (Worker neu gestartet) und darf neu beginnen.
STALE_AFTER = timedelta(hours=1)


def rides_without_weather(profile_id: int) -> "QuerySet[Ride]":
    """
    Draußen gefahren, mit Startpunkt, aber ohne Stundenwerte. Ein fehlgeschlagener Abruf
    beim Import hinterlässt ein `weather_data` ohne `time`; der zählt mit.
    """
    return Ride.objects.filter(
        Q(weather_data__isnull=True) | ~Q(weather_data__has_key="time"),
        athlete_id=profile_id,
        indoor="",
        start_latlng__isnull=False,
        start_date__isnull=False,
    )


def start_weather_backfill(profile: Profile) -> bool:
    """Stößt das Nachholen an. `False`, wenn schon eine Kette läuft oder nichts fehlt."""
    from .tasks import backfill_ride_weather

    if not rides_without_weather(profile.pk).exists():
        return False
    now = timezone.now()
    claimed = (
        Profile.objects.filter(pk=profile.pk, weather_consent_at__isnull=False)
        .filter(
            Q(weather_backfill_at__isnull=True)
            | Q(weather_backfill_at__lt=now - STALE_AFTER)
        )
        .update(weather_backfill_at=now)
    )
    if not claimed:
        return False
    transaction.on_commit(lambda: backfill_ride_weather.delay(profile.pk))
    return True


def _consented_profile(profile_id: int) -> Profile | None:
    return Profile.objects.filter(
        pk=profile_id, weather_consent_at__isnull=False
    ).first()


def _fetch(ride: Ride, profile: Profile) -> bool:
    from .services import add_weather

    stream = RideStream.objects.filter(ride=ride).first()
    stream_data = (
        {"latlng": {"data": stream.latlngs}, "time": {"data": stream.time_series}}
        if stream and stream.latlngs
        else None
    )
    try:
        avg_headwind = add_weather(ride, profile, stream_data)
    except Exception:
        logger.exception("Wetter für Fahrt %s nicht nachgeholt.", ride.pk)
        return False
    if "time" not in (ride.weather_data or {}):
        return False
    if stream:
        stream.avg_headwind = avg_headwind
        stream.save(update_fields=["avg_headwind"])
    return True


def backfill_step(
    profile_id: int, before_id: int | None = None, attempt: int = 0
) -> str:
    """
    Ein Häppchen, neueste Fahrten zuerst: die zählen für die Teile, die jetzt am Rad sind.
    `before_id` ist der Merker, wo es weitergeht; eine Fahrt, für die es kein Wetter gibt,
    wird so übersprungen statt endlos wiederholt.
    """
    from .tasks import backfill_ride_weather

    rides = rides_without_weather(profile_id)
    if before_id is not None:
        rides = rides.filter(pk__lt=before_id)
    ids = list(rides.order_by("-pk").values_list("pk", flat=True)[:BATCH_SIZE])

    misses = 0
    resume_at = before_id
    for ride_id in ids:
        profile = _consented_profile(profile_id)
        if profile is None:
            return _finish(profile_id, "widerrufen")
        ride = Ride.objects.filter(pk=ride_id).first()
        if ride is None:
            continue
        if _fetch(ride, profile):
            misses, attempt = 0, 0
            resume_at = ride_id
        else:
            misses += 1
            if misses >= MAX_MISSES and attempt < MAX_ATTEMPTS:
                _touch(profile_id)
                backfill_ride_weather.apply_async(
                    (profile_id, resume_at, attempt + 1), countdown=RETRY_COUNTDOWN_S
                )
                return "später erneut"
        time.sleep(PAUSE_S)

    if len(ids) < BATCH_SIZE:
        return _finish(profile_id, "fertig")
    _touch(profile_id)
    backfill_ride_weather.delay(profile_id, ids[-1], attempt)
    return "weiter"


def _touch(profile_id: int) -> None:
    Profile.objects.filter(pk=profile_id).update(weather_backfill_at=timezone.now())


def _finish(profile_id: int, outcome: str) -> str:
    """Erst am Ende rechnen: sonst käme je Häppchen eine eigene Warn-Mail."""
    from app_maintenance.api.tasks import recompute_weather_wear_for_bike
    from app_maintenance.models import Bike

    Profile.objects.filter(pk=profile_id).update(weather_backfill_at=None)
    for bike_id in Bike.objects.filter(athlete_id=profile_id).values_list(
        "pk", flat=True
    ):
        recompute_weather_wear_for_bike.delay(bike_id)
    return outcome
