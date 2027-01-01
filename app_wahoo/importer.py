"""
Aus einem Training bei Wahoo eine Fahrt machen.

Gespeichert wird die FIT-Datei des Geräts, über denselben Weg wie jede andere Datei
(`app_dashboard/api/ingest.py`). Nur ohne lesbare Datei (von Hand eingetragen, alte Importe)
nimmt die App die Zahlen der Zusammenfassung: Strecke, Dauer, Höhenmeter, ohne Karte.
"""

import logging
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db.models import TextChoices
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from app_dashboard.api.ingest import DuplicateRide, ingest_file, ingest_manual
from app_dashboard.api.ride_files import ParsedRide, RideFileError, parse_ride_file
from app_dashboard.api.services import usual_mount
from app_dashboard.models import Ride, RideSource

from . import client
from .models import WahooConnection

logger = logging.getLogger("my_app_debug")

#: Data Types in Wahoos Dokumentation, Familie BIKING. 17 ist Motorrad und fehlt mit Absicht.
OUTDOOR_TYPES = {0, 11, 13, 14, 15, 16, 64, 70}
INDOOR_TYPES = {12, 49, 61, 68}
CYCLING_TYPES = OUTDOOR_TYPES | INDOOR_TYPES

#: So heißt ein Training, dem niemand einen Namen gab. Dann heißt es hier nach der Tageszeit.
UNNAMED = {"cycling", "biking"}

FILENAME = "wahoo.fit"
_NAMESPACE = uuid.UUID("6f0f3ff4-2f0e-4f0c-9a52-0c1b5b0d7a11")


class Outcome(TextChoices):
    ADDED = "added"
    KNOWN = "known"
    DUPLICATE = "duplicate"
    DELETED = "deleted"
    NOT_CYCLING = "not_cycling"
    UNFINISHED = "unfinished"
    EMPTY = "empty"


def ride_id(workout_id: int) -> uuid.UUID:
    """Dasselbe Training ergibt immer dieselbe `Ride.external_id`."""
    return uuid.uuid5(_NAMESPACE, str(workout_id))


def import_workout(
    connection: WahooConnection, workout: dict, *, bulk: bool = False
) -> Outcome:
    """
    `workout` ist die Antwort der API. Zweimal dasselbe Training ist kein Problem: Wahoo
    meldet es nach jeder Änderung und nach jedem Fehler noch einmal.
    """
    if workout.get("workout_type_id") not in CYCLING_TYPES:
        return Outcome.NOT_CYCLING
    external_id = ride_id(workout["id"])
    if str(external_id) in connection.deleted_rides:
        return Outcome.DELETED
    profile = connection.profile
    if Ride.objects.filter(athlete=profile, external_id=external_id).exists():
        return Outcome.KNOWN
    summary = workout.get("workout_summary") or client.fetch_workout(
        connection, workout["id"]
    ).get("workout_summary")
    if not summary:
        return Outcome.UNFINISHED  # geplant oder noch nicht hochgeladen

    indoor = (
        usual_mount(profile) if workout["workout_type_id"] in INDOOR_TYPES else None
    )
    common = {
        "source": RideSource.WAHOO,
        "external_id": external_id,
        "bike": connection.target_bike(),
        "name": _name(workout, summary),
        "client_zone": summary.get("time_zone"),
        "bulk": bulk,
    }
    try:
        recording = _recording(summary)
        if recording is not None:
            content, parsed = recording
            result = ingest_file(
                profile,
                parsed,
                content=content,
                filename=FILENAME,
                indoor=indoor,
                **common,
            )
        else:
            figures = _figures(workout, summary)
            if figures is None:
                return Outcome.EMPTY
            result = ingest_manual(profile, indoor=indoor or "", **figures, **common)
    except DuplicateRide:
        return Outcome.DUPLICATE
    if not result.created:
        return Outcome.KNOWN
    if not bulk:
        WahooConnection.objects.filter(pk=connection.pk).update(
            last_ride_at=timezone.now()
        )
    return Outcome.ADDED


def _name(workout: dict, summary: dict) -> str:
    name = str(workout.get("name") or summary.get("name") or "").strip()
    return "" if name.lower() in UNNAMED else name


def _recording(summary: dict) -> tuple[bytes, ParsedRide] | None:
    """Die Datei des Geräts, oder `None`, wenn es keine lesbare gibt."""
    url = (summary.get("file") or {}).get("url")
    if not url:
        return None
    try:
        content = client.download(url)
        return content, parse_ride_file(content, FILENAME)
    except (client.WahooNotFound, RideFileError) as exc:
        logger.info("Wahoo-Datei nicht zu gebrauchen: %s", type(exc).__name__)
        return None


def _figures(workout: dict, summary: dict) -> dict | None:
    """Die Fahrt aus der Zusammenfassung, oder `None` ohne Strecke, Dauer oder Beginn."""
    start = parse_datetime(str(workout.get("starts") or ""))
    distance = _number(summary.get("distance_accum"))
    elapsed = _number(summary.get("duration_total_accum"))
    moving = _number(summary.get("duration_active_accum"))
    if start is None or not distance or not (elapsed or moving):
        return None
    ascent = _number(summary.get("ascent_accum"))
    return {
        "start_local": _at_place(start, summary.get("time_zone")),
        "elapsed_s": round(elapsed or moving),
        "distance_m": distance,
        "figures": {
            "moving_time": round(moving) if moving else None,
            "ascent_m": ascent,
        },
    }


def _at_place(start: datetime, zone: str | None) -> datetime:
    try:
        return start.astimezone(ZoneInfo(zone or "Europe/Berlin"))
    except (ZoneInfoNotFoundError, ValueError):
        return start.astimezone(ZoneInfo("Europe/Berlin"))


def _number(value) -> float | None:
    """Wahoo schickt Zahlen als Text („24909.71“)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if 0 <= number < 10_000_000 else None
