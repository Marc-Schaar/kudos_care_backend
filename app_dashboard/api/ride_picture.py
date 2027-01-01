"""
Was das Bild der Fahrt zum Teilen braucht und nirgends sonst steht: Höhenprofil, Form der
Strecke, Uhrzeit für den Himmel und das Rad. Gezeichnet wird im Browser, das fertige Bild
sieht dieser Server nie.

Nur für selbst aufgezeichnete Fahrten: was aus Strava kommt, darf nach Stravas API Policy
(§5.10) nicht an andere gehen, auch nicht mit Einwilligung.
"""

from datetime import timedelta
from statistics import median

from app_dashboard.models import Ride, RideStream

from .wind import haversine_km

# So viele Stellen hat das Profil höchstens: das Bild ist 1080 Bildpunkte breit und glättet.
PROFILE_STEPS = 360
ROUTE_POINTS = 600
# Ausreißer der GPS-Höhe: ein einzelner Punkt macht keinen Gipfel.
PEAK_WINDOW = 5


def ride_picture(ride: Ride) -> dict:
    stream: RideStream | None = getattr(ride, "streams", None)
    latlngs = (stream.latlngs if stream else None) or [
        (lat, lon) for lon, lat in (ride.track.coords if ride.track else ())
    ]
    started = ride.start_date_utc
    return {
        "profile": None if ride.indoor else _profile(stream),
        "highest_m": None if ride.indoor else _highest(stream),
        "route": None if ride.indoor else _route(latlngs),
        "started_at": started,
        "ended_at": (
            started + timedelta(seconds=ride.elapsed_time)
            if started and ride.elapsed_time
            else None
        ),
        "bike": (
            {"bike_type": ride.bike.bike_type, "brakes": ride.bike.brakes}
            if ride.bike
            else None
        ),
    }


def _along(stream: RideStream) -> list[float]:
    """Gefahrene Meter je Punkt; ohne aufgezeichnete Strecke aus den Koordinaten."""
    if stream.distance and len(stream.distance) == len(stream.latlngs):
        metres, last = [], 0.0
        for value in stream.distance:
            last = max(last, value) if value is not None else last
            metres.append(last)
        return metres
    metres = [0.0]
    for a, b in zip(stream.latlngs, stream.latlngs[1:]):
        metres.append(metres[-1] + haversine_km(a[0], a[1], b[0], b[1]) * 1000)
    return metres


def _profile(stream: RideStream | None) -> list[list[float]] | None:
    """
    [[Lage auf der Strecke 0 bis 1, Höhe in m], …] in gleichen Abständen über die Strecke,
    damit ein Stopp am Gipfel keine Hochebene wird. NULL ohne Höhe.
    """
    if not stream or not stream.altitude:
        return None
    points = [
        (metres, altitude)
        for metres, altitude in zip(_along(stream), stream.altitude)
        if altitude is not None
    ]
    if len(points) < 2 or points[-1][0] <= points[0][0]:
        return None
    start, length = points[0][0], points[-1][0] - points[0][0]
    buckets: dict[int, list[float]] = {}
    for metres, altitude in points:
        step = round((metres - start) / length * (PROFILE_STEPS - 1))
        buckets.setdefault(step, []).append(altitude)
    return [
        [round(step / (PROFILE_STEPS - 1), 4), round(sum(values) / len(values), 1)]
        for step, values in sorted(buckets.items())
    ]


def _highest(stream: RideStream | None) -> float | None:
    known = [a for a in (stream.altitude or []) if a is not None] if stream else []
    if len(known) < PEAK_WINDOW:
        return None
    return round(
        max(
            median(known[i : i + PEAK_WINDOW])
            for i in range(len(known) - PEAK_WINDOW + 1)
        ),
        1,
    )


def _route(latlngs) -> list[list[float]] | None:
    """[[Länge, Breite], …], ausgedünnt."""
    if len(latlngs) < 2:
        return None
    step = max(1, -(-len(latlngs) // ROUTE_POINTS))
    kept = list(latlngs[::step])
    if kept[-1] != latlngs[-1]:
        kept.append(latlngs[-1])
    return [[round(lon, 5), round(lat, 5)] for lat, lon in kept]
