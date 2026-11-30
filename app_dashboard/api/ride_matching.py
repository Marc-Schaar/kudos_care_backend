"""
Ist diese Fahrt schon da? Die einzige Stelle, die das entscheidet.

Dieselbe Fahrt kann auf mehreren Wegen ankommen: im Radcomputer aufgezeichnet und von
uns zu Strava hochgeladen, worauf Strava sie per Webhook und beim nächsten Sync
zurückmeldet; oder ein Garmin lädt sie selbst zu Strava hoch und der Nutzer importiert
zusätzlich die FIT-Datei. Der Abgleich läuft in dieser Reihenfolge:

1. `external_id` — die UUID, die der Client beim Aufzeichnen vergibt und die beim
   Upload als `external_id` mit zu Strava geht. Ob Strava sie bei `GET /activities`
   unverändert zurückgibt, ist nicht dokumentiert; deshalb nur der erste Versuch.
2. Startzeit ± `START_TOLERANCE` und Strecke ± `DISTANCE_TOLERANCE`. Verglichen wird
   in echter UTC (`start_date_utc`); Altfahrten ohne dieses Feld über `start_date`,
   das ist Ortszeit mit `Z` und wird deshalb mit der Ortszeit verglichen.

Zwei Fahrten desselben Athleten, die innerhalb von zwei Minuten starten und gleich lang
sind, sind in der Praxis dieselbe.
"""

import uuid
from datetime import datetime, timedelta

from django.db.models import Q

from app_auth.models import Profile

from ..models import Ride

START_TOLERANCE = timedelta(minutes=2)
DISTANCE_TOLERANCE = 0.05


def find_matching_ride(
    profile: Profile,
    *,
    external_id: str | uuid.UUID | None = None,
    start_utc: datetime | None = None,
    start_local: datetime | None = None,
    distance_m: float | None = None,
    queryset=None,
) -> Ride | None:
    rides = queryset if queryset is not None else Ride.objects.all()
    rides = rides.filter(athlete=profile)

    ext = _as_uuid(external_id)
    if ext is not None:
        hit = rides.filter(external_id=ext).first()
        if hit is not None:
            return hit

    time_filter = Q()
    if start_utc is not None:
        time_filter |= Q(
            start_date_utc__gte=start_utc - START_TOLERANCE,
            start_date_utc__lte=start_utc + START_TOLERANCE,
        )
    if start_local is not None:
        time_filter |= Q(
            start_date_utc__isnull=True,
            start_date__gte=start_local - START_TOLERANCE,
            start_date__lte=start_local + START_TOLERANCE,
        )
    if not time_filter:
        return None

    candidates = [
        ride
        for ride in rides.filter(time_filter).only(
            "id", "distance", "start_date", "start_date_utc", "strava_id", "source"
        )
        if _same_distance(ride.distance, distance_m)
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda r: _time_gap(r, start_utc, start_local))


def _as_uuid(value) -> uuid.UUID | None:
    if value in (None, ""):
        return None
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except ValueError:
        return None


def _same_distance(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        # Ohne Strecke auf einer Seite entscheidet die Zeit allein — eine Rolle ohne
        # Distanz, die zur selben Minute startet, ist dieselbe Fahrt.
        return True
    longer = max(a, b)
    if longer < 100:  # unter 100 m: beide praktisch null
        return True
    return abs(a - b) / longer <= DISTANCE_TOLERANCE


def _time_gap(ride: Ride, start_utc, start_local) -> float:
    if ride.start_date_utc is not None and start_utc is not None:
        return abs((ride.start_date_utc - start_utc).total_seconds())
    if ride.start_date is not None and start_local is not None:
        return abs((ride.start_date - start_local).total_seconds())
    return float("inf")
