"""
Fahrzeit, Höhenmeter und mittlere Leistung einer Fahrt.

Die einzige Quelle für diese drei Zahlen (`Ride.moving_time`, `ascent_m`, `avg_watts`).
Was sich nicht bestimmen lässt, bleibt `None`: die App lässt es dann weg, statt zu raten.

- **Strava** liefert sie fertig. Leistung nur mit `device_watts`, sonst ist sie von Strava
  geschätzt; Höhenmeter nur mit Strecke, eine von Hand eingetragene Aktivität meldet 0.
- **Dateien**: FIT hat sie oft in der Sitzung, sonst rechnet `measure()` sie aus den
  Messpunkten.
"""

from collections.abc import Sequence
from typing import Any

#: Darunter steht das Rad (m/s, 2,5 km/h).
MOVING_SPEED = 0.7
#: So lange wird mindestens gemittelt: einzelne GPS-Punkte zappeln auch im Stand.
MOVING_WINDOW_S = 10
#: Hysterese gegen Höhenrauschen, wie im Radcomputer (`ride-recorder.ts`).
ASCENT_STEP_M = 2.0

FIELDS = ("moving_time", "ascent_m", "avg_watts")

Series = Sequence[float | None]


def figures_from_strava(activity: dict[str, Any]) -> dict[str, float | int | None]:
    """Die drei Felder aus einer Strava-Aktivität (Liste oder Detail)."""
    has_track = bool((activity.get("map") or {}).get("summary_polyline"))
    return {
        "moving_time": activity.get("moving_time") or None,
        "ascent_m": activity.get("total_elevation_gain") if has_track else None,
        "avg_watts": (
            activity.get("average_watts") if activity.get("device_watts") else None
        ),
    }


def measure(
    offsets: Sequence[float],
    *,
    distance: Series | None = None,
    velocity: Series | None = None,
    altitude: Series | None = None,
    watts: Series | None = None,
) -> dict[str, float | int | None]:
    """
    Die drei Felder aus Messreihen, je Wert ein Zeitpunkt in `offsets` (Sekunden ab
    Start). `distance` zählt ab Start hoch und geht `velocity` vor.
    """
    windows = _moving_windows(offsets, distance, velocity)
    moving = sum(end - start for start, end, _, _ in windows) if windows else None
    return {
        "moving_time": round(moving) if moving else None,
        "ascent_m": _ascent(altitude),
        "avg_watts": _average_watts(watts, windows),
    }


def _moving_windows(
    offsets: Sequence[float], distance: Series | None, velocity: Series | None
) -> list[tuple[float, float, int, int]] | None:
    """
    Fenster von mindestens `MOVING_WINDOW_S`, in denen das Rad fuhr, als
    `(Beginn, Ende, erster Index, letzter Index)`. `None`, wenn weder Strecke noch
    Tempo vorliegt. Eine Pause ist ein Fenster mit viel Zeit und wenig Strecke, egal
    ob das Gerät dabei weiter aufzeichnet oder eine Lücke lässt.
    """
    if distance is not None and any(v is not None for v in distance):
        covered = _filled(distance)
    elif velocity is not None and any(v is not None for v in velocity):
        covered = [0.0]
        for i in range(1, len(offsets)):
            step = max(0.0, offsets[i] - offsets[i - 1])
            covered.append(covered[-1] + (velocity[i] or 0.0) * step)
    else:
        return None

    windows = []
    first = 0
    for i in range(1, len(offsets)):
        span = offsets[i] - offsets[first]
        if span < MOVING_WINDOW_S and i < len(offsets) - 1:
            continue
        if span > 0 and (covered[i] - covered[first]) / span >= MOVING_SPEED:
            windows.append((offsets[first], offsets[i], first, i))
        first = i
    return windows


def _filled(values: Series) -> list[float]:
    """Fehlende Werte übernehmen den letzten: die Strecke steht, bis etwas anderes da ist."""
    result: list[float] = []
    last = next((v for v in values if v is not None), 0.0)
    for value in values:
        last = value if value is not None else last
        result.append(last)
    return result


def _ascent(altitude: Series | None) -> float | None:
    known = [v for v in (altitude or []) if v is not None]
    if len(known) < 2:
        return None
    total, reference = 0.0, known[0]
    for value in known[1:]:
        if value - reference >= ASCENT_STEP_M:
            total += value - reference
            reference = value
        elif reference - value >= ASCENT_STEP_M:
            reference = value
    return round(total, 1)


def _average_watts(
    watts: Series | None, windows: list[tuple[float, float, int, int]] | None
) -> float | None:
    """Mittel über die Fahrzeit, Rollen ohne Treten (0 W) zählt mit, Pausen nicht."""
    if watts is None:
        return None
    if windows is None:
        used = list(watts)
    else:
        used = [v for _, _, a, b in windows for v in watts[a + 1 : b + 1]]
    known = [v for v in used if v is not None]
    if not any(known):
        return None
    return round(sum(known) / len(known), 1)
