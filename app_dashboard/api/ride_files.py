"""
Fahrten aus Dateien: GPX, TCX und FIT in eine gemeinsame Form bringen.

`parse_ride_file()` liefert ein `ParsedRide` mit dem Start in echter UTC, der Dauer,
der Strecke und den GPS-Punkten samt Sekunden ab Start. `stream_data()` bringt die
Punkte in die Form von Stravas Streams (`{"latlng": {"data": ...}, "time": {"data":
...}}`) — damit rechnen Wind, Regen und Verschleiß mit genau denselben Funktionen wie
für eine Strava-Fahrt. Höhe, Leistung, Geschwindigkeit, Distanz und Temperatur gehen,
wo die Datei sie hat, als `altitude`/`watts`/`velocity_smooth`/`distance`/`temp` mit,
je GPS-Punkt (Aero-Auswertung, `aero.py`).

Die Dateien kommen vom Nutzer, sind also fremde Eingaben: XML nur über `defusedxml`
(sonst legt eine präparierte GPX-Datei mit verschachtelten Entities den Server lahm),
eine Obergrenze für Größe und Punktzahl, und jede Zeitangabe wird geprüft.
"""

import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from io import BytesIO

import defusedxml.ElementTree as SafeET
import fitdecode
from django.utils.translation import gettext as _

from .ride_figures import measure
from .ride_sport import UNKNOWN, kind_of, sounds_indoor

MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_POINTS = 200_000
SEMICIRCLE_TO_DEG = 180 / 2**31


class RideFileError(Exception):
    def __init__(self, message: str, code: str = "invalid_file"):
        super().__init__(message)
        self.message = message
        self.code = code


@dataclass
class ParsedRide:
    format: str
    start_utc: datetime
    elapsed_s: int
    distance_m: float | None
    name: str = ""
    points: list[tuple[float, float]] = field(default_factory=list)
    #: Sekunden ab Start, je Punkt in `points`.
    offsets: list[int] = field(default_factory=list)
    #: Je Punkt in `points`, `None` wo der Wert fehlt. Fehlt ein Schlüssel, hat die
    #: Datei den Wert nie.
    extras: dict[str, list[float | None]] = field(default_factory=dict)
    #: Dasselbe für alle Messpunkte, auch die ohne Position (Rolle).
    all_offsets: list[int] = field(default_factory=list)
    all_extras: dict[str, list[float | None]] = field(default_factory=dict)
    #: Fahrzeit, Höhenmeter, Leistung (`ride_figures.FIELDS`).
    figures: dict[str, float | int | None] = field(default_factory=dict)
    #: `ride_sport`: "cycling", "other" oder "" (sagt die Datei nicht).
    sport: str = UNKNOWN
    #: Die Datei selbst sagt „Rolle“ oder „virtuell“.
    indoor: bool = False

    def without_position(self) -> "ParsedRide":
        """Dieselbe Fahrt ohne Ort: auf der Rolle zählt nur, was gemessen wurde."""
        return replace(self, points=[], offsets=[], extras={})

    def stream_data(self) -> dict | None:
        if len(self.points) < 2:
            # Rolle: keine Strecke, aber vielleicht Leistung.
            if self.points or "watts" not in self.all_extras:
                return None
            return {
                "latlng": {"data": []},
                "time": {"data": list(self.all_offsets)},
                **{k: {"data": list(v)} for k, v in self.all_extras.items()},
            }
        data = {
            "latlng": {"data": [[lat, lon] for lat, lon in self.points]},
            "time": {"data": list(self.offsets)},
        }
        for key, values in self.extras.items():
            data[key] = {"data": list(values)}
        return data


#: Stream-Namen wie bei Strava -> Attribut von `_Sample`.
EXTRA_STREAMS = {
    "altitude": "alt",
    "watts": "power",
    "velocity_smooth": "speed",
    "distance": "distance",
    "temp": "temp",
}


@dataclass
class _Sample:
    time: datetime
    lat: float | None = None
    lon: float | None = None
    distance: float | None = None
    alt: float | None = None
    power: float | None = None
    #: m/s
    speed: float | None = None
    #: Grad Celsius
    temp: float | None = None


def parse_ride_file(content: bytes, filename: str = "") -> ParsedRide:
    if not content:
        raise RideFileError(_("Die Datei ist leer."))
    if len(content) > MAX_FILE_BYTES:
        raise RideFileError(_("Die Datei ist größer als 25 MB."), code="file_too_large")

    kind = detect_format(content, filename)
    if kind == "fit":
        samples, summary = _parse_fit(content)
    elif kind == "gpx":
        samples, summary = _parse_gpx(content)
    elif kind == "tcx":
        samples, summary = _parse_tcx(content)
    else:
        raise RideFileError(
            _("Unbekanntes Format. Unterstützt werden GPX, TCX und FIT."),
            code="unsupported_format",
        )
    return _assemble(kind, samples, summary)


def detect_format(content: bytes, filename: str = "") -> str | None:
    # FIT: Header-Länge 12 oder 14 Byte, Signatur ".FIT" an Stelle 8.
    if len(content) >= 12 and content[8:12] == b".FIT":
        return "fit"
    head = content[:2048].lstrip().lower()
    if b"<gpx" in head:
        return "gpx"
    if b"<trainingcenterdatabase" in head:
        return "tcx"
    ext = filename.rsplit(".", 1)[-1].lower()
    return ext if ext in ("gpx", "tcx", "fit") else None


# ── Zusammenbauen ───────────────────────────────────────────────────────────


def _assemble(kind: str, samples: list[_Sample], summary: dict) -> ParsedRide:
    samples = sorted((s for s in samples if s.time is not None), key=lambda s: s.time)
    start = summary.get("start") or (samples[0].time if samples else None)
    if start is None:
        raise RideFileError(
            _(
                "Die Datei enthält keine Zeitangaben. Eine geplante Route ist noch keine "
                "Fahrt — lade die aufgezeichnete Datei hoch."
            ),
            code="no_timestamps",
        )
    if start > datetime.now(dt_timezone.utc) + timedelta(hours=1):
        raise RideFileError(_("Die Fahrt liegt in der Zukunft."), code="future_ride")

    end = samples[-1].time if samples else start
    elapsed = summary.get("elapsed_s")
    if elapsed is None:
        elapsed = (end - start).total_seconds()
    elapsed_s = max(0, int(round(elapsed)))

    points: list[tuple[float, float]] = []
    offsets: list[int] = []
    extras: dict[str, list[float | None]] = {key: [] for key in EXTRA_STREAMS}
    all_offsets = [
        max(0, int(round((s.time - start).total_seconds()))) for s in samples
    ]
    all_extras = {
        key: [_plausible(attr, getattr(s, attr)) for s in samples]
        for key, attr in EXTRA_STREAMS.items()
    }
    for s in samples:
        if s.lat is None or s.lon is None:
            continue
        if not (-90 <= s.lat <= 90 and -180 <= s.lon <= 180):
            continue
        if s.lat == 0 and s.lon == 0:  # fehlender Fix, als 0/0 gespeichert
            continue
        points.append((s.lat, s.lon))
        offsets.append(max(0, int(round((s.time - start).total_seconds()))))
        for key, attr in EXTRA_STREAMS.items():
            extras[key].append(_plausible(attr, getattr(s, attr)))
    if len(points) > MAX_POINTS:
        raise RideFileError(
            _("Die Datei enthält zu viele Punkte."), code="too_many_points"
        )

    distance = summary.get("distance_m")
    if distance is None:
        recorded = [s.distance for s in samples if s.distance is not None]
        if recorded:
            distance = max(recorded)
    if distance is None and len(points) >= 2:
        distance = _path_length(points)

    return ParsedRide(
        figures=_figures(
            summary, elapsed_s, points, offsets, all_offsets, _measured(all_extras)
        ),
        format=kind,
        start_utc=start,
        elapsed_s=elapsed_s,
        distance_m=float(distance) if distance is not None else None,
        name=(summary.get("name") or "").strip()[:255],
        points=points,
        offsets=offsets,
        extras=_measured(extras),
        all_offsets=all_offsets,
        all_extras=_measured(all_extras),
        sport=kind_of(summary.get("sport")),
        indoor=sounds_indoor(summary.get("sport"), summary.get("sub_sport")),
    )


def _figures(summary, elapsed_s, points, offsets, all_offsets, extras) -> dict:
    """
    Was das Gerät in der Sitzung selbst angibt, sonst aus den Messpunkten gerechnet.
    Ohne aufgezeichnete Strecke und ohne Tempo (GPX) zählt der Weg zwischen den Punkten.
    """
    figures = measure(
        all_offsets,
        distance=extras.get("distance"),
        velocity=extras.get("velocity_smooth"),
        altitude=extras.get("altitude"),
        watts=extras.get("watts"),
    )
    if figures["moving_time"] is None and len(points) >= 2:
        covered = [0.0]
        for (lat1, lon1), (lat2, lon2) in zip(points, points[1:]):
            covered.append(covered[-1] + _haversine_m(lat1, lon1, lat2, lon2))
        figures["moving_time"] = measure(offsets, distance=covered)["moving_time"]
    if figures["moving_time"] is None and summary.get("timer_s"):
        figures["moving_time"] = round(summary["timer_s"])
    for key in ("moving_time", "ascent_m", "avg_watts"):
        if summary.get(key) is not None:
            figures[key] = summary[key]
    if figures["moving_time"] is not None:
        figures["moving_time"] = min(int(figures["moving_time"]), elapsed_s) or None
    return figures


def _measured(streams: dict[str, list[float | None]]) -> dict:
    """Nur die Reihen, in denen überhaupt etwas steht."""
    return {k: v for k, v in streams.items() if any(x is not None for x in v)}


#: Was außerhalb liegt, ist ein Messfehler oder ein Ausreißer der Datei, kein Wert.
_RANGES = {
    "alt": (-500.0, 9000.0),
    "power": (0.0, 2500.0),
    "speed": (0.0, 40.0),
    "distance": (0.0, 2_000_000.0),
    "temp": (-50.0, 60.0),
}


def _plausible(attr: str, value) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    if math.isnan(value):
        return None
    low, high = _RANGES[attr]
    return float(value) if low <= value <= high else None


def _path_length(points: list[tuple[float, float]]) -> float:
    total = 0.0
    for (lat1, lon1), (lat2, lon2) in zip(points, points[1:]):
        total += _haversine_m(lat1, lon1, lat2, lon2)
    return total


def _haversine_m(lat1, lon1, lat2, lon2) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _parse_time(text: str | None) -> datetime | None:
    if not text:
        return None
    value = text.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:  # GPX/TCX schreiben UTC vor; ohne Zone als UTC lesen
        parsed = parsed.replace(tzinfo=dt_timezone.utc)
    return parsed.astimezone(dt_timezone.utc)


def _float(text: str | None) -> float | None:
    """„NaN“ und „INF“ sind für `float()` Zahlen, für JSON nicht: eine solche Datei
    legte sonst die ganze Fahrtenliste lahm."""
    try:
        value = float(text) if text not in (None, "") else None
    except ValueError:
        return None
    return value if value is not None and math.isfinite(value) else None


# ── XML (GPX, TCX) ──────────────────────────────────────────────────────────


def _xml_root(content: bytes):
    try:
        return SafeET.fromstring(content)
    except SafeET.ParseError:
        raise RideFileError(_("Die Datei ist kein gültiges XML."))
    except Exception:  # defusedxml: DTDForbidden, EntitiesForbidden, ...
        raise RideFileError(_("Die Datei enthält nicht erlaubte XML-Konstrukte."))


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(node, name: str):
    return [c for c in node if _local(c.tag) == name]


def _child_text(node, name: str) -> str | None:
    for c in node:
        if _local(c.tag) == name:
            return c.text
    return None


def _iter(node, name: str):
    return (n for n in node.iter() if _local(n.tag) == name)


def _descendant_text(node, names: tuple[str, ...]) -> str | None:
    for n in node.iter():
        if n is not node and _local(n.tag) in names and n.text:
            return n.text
    return None


def _parse_gpx(content: bytes):
    root = _xml_root(content)
    samples = []
    for pt in _iter(root, "trkpt"):
        samples.append(
            _Sample(
                time=_parse_time(_child_text(pt, "time")),
                lat=_float(pt.get("lat")),
                lon=_float(pt.get("lon")),
                alt=_float(_child_text(pt, "ele")),
                # Leistung und Temperatur stehen je nach Gerät unter verschiedenen
                # Namensräumen in <extensions> (gpxtpx, pwr, eigene): der lokale Name zählt.
                power=_float(_descendant_text(pt, ("power", "PowerInWatts", "Watts"))),
                speed=_float(_descendant_text(pt, ("speed",))),
                temp=_float(_descendant_text(pt, ("atemp", "temp"))),
            )
        )
        if len(samples) > MAX_POINTS:
            raise RideFileError(
                _("Die Datei enthält zu viele Punkte."), code="too_many_points"
            )

    name = sport = ""
    for trk in _iter(root, "trk"):
        name = _child_text(trk, "name") or ""
        sport = _child_text(trk, "type") or ""
        break
    if not name:
        for meta in _iter(root, "metadata"):
            name = _child_text(meta, "name") or ""
            break
    return samples, {"name": name, "sport": sport}


def _parse_tcx(content: bytes):
    root = _xml_root(content)
    activity = next(_iter(root, "Activity"), None)
    if activity is None:
        raise RideFileError(_("Die TCX-Datei enthält keine Aktivität."))

    samples = []
    for tp in _iter(activity, "Trackpoint"):
        position = next(iter(_children(tp, "Position")), None)
        samples.append(
            _Sample(
                time=_parse_time(_child_text(tp, "Time")),
                lat=(
                    _float(_child_text(position, "LatitudeDegrees"))
                    if position is not None
                    else None
                ),
                lon=(
                    _float(_child_text(position, "LongitudeDegrees"))
                    if position is not None
                    else None
                ),
                distance=_float(_child_text(tp, "DistanceMeters")),
                alt=_float(_child_text(tp, "AltitudeMeters")),
                power=_float(_descendant_text(tp, ("Watts",))),
                speed=_float(_descendant_text(tp, ("Speed",))),
            )
        )
        if len(samples) > MAX_POINTS:
            raise RideFileError(
                _("Die Datei enthält zu viele Punkte."), code="too_many_points"
            )

    laps = _children(activity, "Lap")
    summary: dict = {
        "name": _child_text(activity, "Notes") or "",
        "sport": activity.get("Sport") or "",
    }
    if laps:
        summary["start"] = _parse_time(laps[0].get("StartTime"))
        times = [_float(_child_text(lap, "TotalTimeSeconds")) for lap in laps]
        dists = [_float(_child_text(lap, "DistanceMeters")) for lap in laps]
        # Rundenzeiten sind Bewegungszeit ohne Pausen; die Gesamtdauer kommt aus den
        # Trackpoints (erster bis letzter), wie bei Strava `elapsed_time`. Fahrzeit werden
        # die Runden nur, wenn sich aus den Punkten keine rechnen lässt (`_figures`).
        if all(t is not None for t in times):
            summary["timer_s"] = sum(times)
        if all(d is not None for d in dists) and any(dists):
            summary["distance_m"] = sum(dists)
        if not samples and all(t is not None for t in times):
            summary["elapsed_s"] = sum(times)
    return samples, summary


# ── FIT ─────────────────────────────────────────────────────────────────────


def _fit_time(value) -> datetime | None:
    if isinstance(value, datetime):
        return (
            value.replace(tzinfo=dt_timezone.utc)
            if value.tzinfo is None
            else value.astimezone(dt_timezone.utc)
        )
    return None


def _parse_fit(content: bytes):
    samples: list[_Sample] = []
    summary: dict = {}
    file_type = None
    try:
        with fitdecode.FitReader(
            BytesIO(content),
            check_crc=fitdecode.CrcCheck.WARN,
            error_handling=fitdecode.ErrorHandling.WARN,
        ) as reader:
            for frame in reader:
                if not isinstance(frame, fitdecode.FitDataMessage):
                    continue
                if frame.name == "record":
                    sample = _fit_record(frame)
                    if sample is not None:
                        samples.append(sample)
                        if len(samples) > MAX_POINTS:
                            raise RideFileError(
                                _("Die Datei enthält zu viele Punkte."),
                                code="too_many_points",
                            )
                elif frame.name == "file_id":
                    file_type = _fit_value(frame, "type")
                elif frame.name == "sport" and "sport" not in summary:
                    summary["sport"] = _fit_value(frame, "sport")
                    summary["sub_sport"] = _fit_value(frame, "sub_sport")
                elif frame.name == "session" and "start" not in summary:
                    for key in ("sport", "sub_sport"):
                        value = _fit_value(frame, key)
                        if value is not None:
                            summary[key] = value
                    summary["start"] = _fit_time(_fit_value(frame, "start_time"))
                    elapsed = _fit_value(frame, "total_elapsed_time")
                    if elapsed is not None:
                        summary["elapsed_s"] = float(elapsed)
                    distance = _fit_value(frame, "total_distance")
                    if distance is not None:
                        summary["distance_m"] = float(distance)
                    summary.update(_fit_figures(frame))
    except RideFileError:
        raise
    except Exception:
        raise RideFileError(_("Die FIT-Datei ist beschädigt oder unvollständig."))
    # Ein Archiv von Garmin ist voll davon: Schlaf, Puls, Einstellungen, geplante Strecken.
    if file_type not in (None, "activity") and "start" not in summary:
        raise RideFileError(
            _("Die Datei enthält keine aufgezeichnete Fahrt."), code="not_an_activity"
        )
    if summary.get("start") is None:
        summary.pop("start", None)
    return samples, summary


def _fit_figures(frame) -> dict:
    """Fahrzeit, Höhenmeter und Leistung, soweit die Sitzung sie nennt."""
    fields = {
        "moving_time": "total_moving_time",
        "timer_s": "total_timer_time",
        "ascent_m": "total_ascent",
        "avg_watts": "avg_power",
    }
    values = {key: _fit_value(frame, name) for key, name in fields.items()}
    # 0 steht bei manchen Geräten für „nicht gemessen“; nur flach darf 0 sein.
    return {
        key: float(value)
        for key, value in values.items()
        if isinstance(value, (int, float)) and (value > 0 or key == "ascent_m")
    }


def _fit_value(frame, name: str):
    if not frame.has_field(name):
        return None
    return frame.get_value(name, fallback=None)


def _fit_record(frame) -> _Sample | None:
    time = _fit_time(_fit_value(frame, "timestamp"))
    if time is None:
        return None
    lat = _fit_value(frame, "position_lat")
    lon = _fit_value(frame, "position_long")
    alt = _fit_value(frame, "enhanced_altitude")
    speed = _fit_value(frame, "enhanced_speed")
    return _Sample(
        time=time,
        lat=lat * SEMICIRCLE_TO_DEG if isinstance(lat, (int, float)) else None,
        lon=lon * SEMICIRCLE_TO_DEG if isinstance(lon, (int, float)) else None,
        distance=_fit_value(frame, "distance"),
        alt=alt if alt is not None else _fit_value(frame, "altitude"),
        power=_fit_value(frame, "power"),
        speed=speed if speed is not None else _fit_value(frame, "speed"),
        temp=_fit_value(frame, "temperature"),
    )
