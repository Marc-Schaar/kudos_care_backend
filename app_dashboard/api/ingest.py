"""
Fahrten ohne Strava anlegen: aus einer Datei (Radcomputer oder Import) oder von Hand.

Der Rest der App kennt nur eine Art Fahrt. Damit sie sich wie eine Strava-Fahrt
verhält, bekommt sie dieselben Felder in derselben Bedeutung:

- `start_date` ist **Ortszeit, als UTC beschriftet** (wie Stravas `start_date_local`).
  Darauf hängen Nutzungszeiträume, Wetterfenster und Jahresgrenzen. Dateien liefern
  UTC; die Zone kommt aus dem Startpunkt (`timezonefinder`), ohne GPS aus der Angabe
  des Clients, sonst Europe/Berlin wie `usage.ride_clock_now()`.
- `start_date_utc` ist die echte UTC, für den Abgleich (`ride_matching.py`).
- Wetter, Wind, Regen, Stream und Verschleiß laufen über `services.enrich_ride()`,
  dieselbe Funktion wie beim Strava-Import.

Idempotent über `external_id`: schickt der Client dieselbe Fahrt noch einmal (Funkloch,
Doppelklick), kommt die vorhandene zurück. Die Sperre auf das Profil verhindert, dass
zwei gleichzeitige Requests beide anlegen.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from datetime import timezone as dt_timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.contrib.gis.geos import LineString, Point
from django.db import transaction

from app_auth.models import Profile
from app_maintenance.models import Bike

from .. import ride_source
from ..models import AUTOMATIC_SOURCES, Ride, RideSource
from .bulk_import import settle_later, thin
from .ride_files import ParsedRide
from .ride_matching import find_matching_ride, find_overlapping_ride
from .services import (
    GeoSimplifyService,
    enrich_ride,
    save_stream,
    usual_mount,
)

logger = logging.getLogger("my_app_debug")

DEFAULT_ZONE = "Europe/Berlin"

_finder = None


def zone_for(lat: float | None, lon: float | None, fallback: str | None) -> ZoneInfo:
    """Zeitzone am Startpunkt, sonst die des Clients, sonst Europe/Berlin."""
    global _finder
    if lat is not None and lon is not None:
        try:
            if _finder is None:  # 0,7 s Ladezeit: erst beim ersten Bedarf
                from timezonefinder import TimezoneFinder

                _finder = TimezoneFinder()
            name = _finder.timezone_at(lng=lon, lat=lat)
            if name:
                return ZoneInfo(name)
        except Exception:
            logger.exception("Zeitzone aus Koordinaten nicht bestimmbar.")
    for candidate in (fallback, DEFAULT_ZONE):
        if candidate:
            try:
                return ZoneInfo(candidate)
            except (ZoneInfoNotFoundError, ValueError):
                continue
    return ZoneInfo(DEFAULT_ZONE)


def local_as_utc_label(start_utc: datetime, zone: ZoneInfo) -> datetime:
    """Die Wanduhrzeit am Ort, als UTC beschriftet — Stravas `start_date_local`."""
    return start_utc.astimezone(zone).replace(tzinfo=dt_timezone.utc)


class DuplicateRide(Exception):
    def __init__(self, ride: Ride):
        super().__init__(ride.pk)
        self.ride = ride


@dataclass
class IngestResult:
    ride: Ride
    created: bool


def ingest_file(
    profile: Profile,
    parsed: ParsedRide,
    *,
    content: bytes,
    filename: str,
    source: str,
    external_id: uuid.UUID | None,
    bike: Bike | None,
    name: str = "",
    client_zone: str | None = None,
    aero_positions: list | None = None,
    indoor: str | None = None,
    bulk: bool = False,
    device_name: str = "",
) -> IngestResult:
    """
    Legt eine Fahrt aus einer Datei an. `aero_positions` sind die Positionsmarken aus
    dem Radcomputer (Sekunden ab Start), schon geprüft (`aero.validate_markers`). Wirft
    `DuplicateRide`, wenn dieselbe Fahrt mit anderer `external_id` schon da ist (etwa von
    Strava, weil der Garmin sie selbst hochgeladen hat).

    `indoor` (`IndoorMount`): auf der Rolle. Koordinaten aus der Datei zählen dann nicht —
    sie wären die Wohnadresse, und das Wetter draußen hat die Kette nicht nass gemacht.
    `None` heißt: der Client weiß es nicht, dann gilt, was in der Datei steht.

    `bulk`: eine von vielen aus einem Archiv. Wetter und Verschleiß rechnet
    `bulk_import.py` danach für alle zusammen.
    """
    if indoor is None:
        indoor = usual_mount(profile) if parsed.indoor else ""
    if indoor:
        parsed = parsed.without_position()
    first = parsed.points[0] if parsed.points else (None, None)
    zone = zone_for(first[0], first[1], client_zone)
    start_local = local_as_utc_label(parsed.start_utc, zone)

    with transaction.atomic():
        Profile.objects.select_for_update().filter(pk=profile.pk).first()
        if external_id is not None:
            existing = Ride.objects.filter(
                athlete=profile, external_id=external_id
            ).first()
            if existing is not None:
                return IngestResult(existing, created=False)

        _refuse_duplicate(
            profile,
            source,
            start_utc=parsed.start_utc,
            start_local=start_local,
            distance_m=parsed.distance_m,
            elapsed_s=parsed.elapsed_s,
        )

        ride = Ride(
            athlete=profile,
            bike=bike,
            source=source,
            external_id=external_id or uuid.uuid4(),
            name=(name or parsed.name or _default_name(start_local))[:255],
            distance=parsed.distance_m,
            start_date=start_local,
            start_date_utc=parsed.start_utc,
            elapsed_time=parsed.elapsed_s,
            **parsed.figures,
            start_latlng=(
                Point(first[1], first[0], srid=4326) if parsed.points else None
            ),
            track=_track(parsed),
            aero_positions=aero_positions or [],
            indoor=indoor,
            device_name=device_name if source in AUTOMATIC_SOURCES else "",
        )
        ride.save()
        ride_source.store(ride, content, parsed.format)
        ride.save(update_fields=["source_file"])

    # Wetter & Co. nach dem Commit: Open-Meteo kann dauern, und die Fahrt soll
    # auch dann stehen, wenn das Wetter ausfällt.
    if bulk:
        save_stream(ride, thin(parsed.stream_data()), None)
        settle_later(profile, ride)
    else:
        _enrich_safely(ride, profile, parsed.stream_data())
    return IngestResult(ride, created=True)


def _refuse_duplicate(
    profile: Profile,
    source: str,
    *,
    start_utc: datetime,
    start_local: datetime,
    distance_m: float | None,
    elapsed_s: int,
) -> None:
    """Wirft `DuplicateRide`, wenn die Fahrt unter anderer `external_id` schon da ist."""
    duplicate = find_matching_ride(
        profile, start_utc=start_utc, start_local=start_local, distance_m=distance_m
    )
    if duplicate is None and source in AUTOMATIC_SOURCES:
        duplicate = find_overlapping_ride(
            profile, start_utc=start_utc, elapsed_s=elapsed_s
        )
    if duplicate is not None:
        raise DuplicateRide(duplicate)


def ingest_manual(
    profile: Profile,
    *,
    name: str,
    start_local: datetime,
    elapsed_s: int,
    distance_m: float,
    bike: Bike | None,
    external_id: uuid.UUID | None,
    client_zone: str | None = None,
    source: str = RideSource.MANUAL,
    figures: dict[str, float | int | None] | None = None,
    indoor: str = "",
    bulk: bool = False,
) -> IngestResult:
    """
    Eine Fahrt ohne Datei. `start_local` ist die Wanduhrzeit, wie der Nutzer sie
    eingibt (ohne Zone), und wird so gespeichert, wie Strava `start_date_local`
    speichert. Ohne Ort gibt es kein Wetter; km und Tage zählen trotzdem.

    Was jemand von Hand einträgt, meint er so. Kommt die Fahrt von selbst
    (`AUTOMATIC_SOURCES`), wird sie wie eine Datei mit den vorhandenen verglichen.
    """
    naive = start_local.replace(tzinfo=None)
    zone = zone_for(None, None, client_zone)
    start_utc = naive.replace(tzinfo=zone).astimezone(dt_timezone.utc)
    with transaction.atomic():
        Profile.objects.select_for_update().filter(pk=profile.pk).first()
        if external_id is not None:
            existing = Ride.objects.filter(
                athlete=profile, external_id=external_id
            ).first()
            if existing is not None:
                return IngestResult(existing, created=False)
        if source in AUTOMATIC_SOURCES:
            _refuse_duplicate(
                profile,
                source,
                start_utc=start_utc,
                start_local=naive.replace(tzinfo=dt_timezone.utc),
                distance_m=distance_m,
                elapsed_s=elapsed_s,
            )
        ride = Ride.objects.create(
            athlete=profile,
            bike=bike,
            source=source,
            external_id=external_id or uuid.uuid4(),
            name=(name or _default_name(naive))[:255],
            distance=distance_m,
            start_date=naive.replace(tzinfo=dt_timezone.utc),
            start_date_utc=start_utc,
            elapsed_time=elapsed_s,
            indoor=indoor,
            **(figures or {}),
        )
    if bulk:
        settle_later(profile, ride)
    else:
        _enrich_safely(ride, profile, None)
    return IngestResult(ride, created=True)


def _enrich_safely(ride: Ride, profile: Profile, stream_data: dict | None) -> None:
    try:
        enrich_ride(ride, profile, stream_data)
    except Exception:
        # Die Fahrt ist gespeichert; Wetter lässt sich mit recompute_wind nachholen.
        logger.exception("Anreichern von Fahrt %s fehlgeschlagen.", ride.pk)


def _track(parsed: ParsedRide) -> LineString | None:
    if len(parsed.points) < 2:
        return None
    coords = [(lon, lat) for lat, lon in parsed.points]
    reduced = GeoSimplifyService.reduce_track(coords, tolerance=0.001)
    if len(reduced) < 2:
        return None
    return LineString(reduced, srid=4326)


def _default_name(start_local: datetime) -> str:
    hour = start_local.hour
    if hour < 11:
        part = "Morgenrunde"
    elif hour < 14:
        part = "Mittagsrunde"
    elif hour < 18:
        part = "Nachmittagsrunde"
    else:
        part = "Abendrunde"
    return part
