"""
Aerodynamik aus Leistung, Tempo, Höhe und Wind — die einzige Quelle für CdA und den
Vergleich von Sitzpositionen. Der Radcomputer rechnet live mit einer markierten Kopie
(`kudos_care_frontend/.../app-radcomputer/core/aero.ts`); Konstanten und Formel dort
nachziehen, beide Tests prüfen dasselbe Beispiel (250 W, 36 km/h -> CdA 0,3513).

Leistungsbilanz je Fenster von ~20 s:

    P·η = ½·ρ·CdA·v_luft·|v_luft|·v + Crr·m·g·v + m·g·Δh/Δt + m·(v_e² − v_s²)/(2·Δt)

nach CdA aufgelöst: `y = CdA · x` mit `y` = Leistung, die in die Luft geht, und
`x = ½·ρ·v_luft·|v_luft|·v`.

**Warum der Vergleich zweier Positionen die Hauptaussage ist:** Ein absoluter CdA ist
schwer zu treffen. 1 m/s Fehler im Modellwind verschiebt ihn bei 30 km/h um ~25 %, mehr
als der Unterschied zwischen Bremsgriffen und Unterlenker. Innerhalb einer Fahrt sind die
meisten Fehler aber dieselben (Leistungsmesser, Masse, Rollwiderstand, Luftdichte, der
Fehlervektor des Modellwinds) und kürzen sich im Verhältnis heraus — solange beide
Positionen **in derselben Richtung und zeitlich nah** gefahren werden. Der Windfehler ist
ein fester Vektor, wirkt aber hin als Gegen- und zurück als Rückenwind: Bremsgriffe hin,
Unterlenker zurück läge um ~60 % daneben. Deshalb vergleicht `_compare()` nur innerhalb
von Fächern gleicher Richtung (45°) und Zeit (30 min).

**Absoluter CdA:** Enthält die Fahrt mehrere Richtungen, lässt sich der Windfehler als
ein Vektor `(a, b)` mitschätzen (`_fit()`, Gittersuche). Erst damit wird der absolute
Wert brauchbar; ohne Richtungswechsel bleibt er aus.
"""

import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import datetime

import numpy as np
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop

from .wind import calculate_heading, haversine_km, hour_epochs, weather_at

VERSION = 1

G = 9.80665
ETA = 0.975  # Antrieb
R_AIR = 287.05
WIND_HEIGHT_FACTOR = 0.7  # 10 m -> ~1 m, logarithmisches Profil

WINDOW_S = 20
MIN_WINDOW_S = 15
MAX_GAP_S = 5
SETTLE_S = 10  # nach dem Umsitzen verworfen

# Ein Fenster ist "ruhig", wenn nichts außer Luft und Rollen die Leistung frisst.
MIN_SPEED = 22 / 3.6
MIN_POWER = 100.0
MAX_GRADE = 0.02
MAX_ACCEL = 0.15  # m/s²
MAX_TURN_DEG = 20.0
MIN_STRAIGHTNESS = 0.9
COAST_WATTS = 30.0
MAX_COAST_SHARE = 0.15

SECTOR_DEG = 45
TIME_BUCKET_S = 1800
MIN_PER_GROUP = 3  # Fenster je Position und Fach
MIN_CALM_WINDOWS = 6
MIN_REL_SE = 0.01  # kein Fach soll allein den Ausschlag geben

GRID_STEP = 0.25
GRID_LIMIT = 4.0  # m/s; ohne Modellwind wird der ganze Wind gesucht
GRID_LIMIT_NO_WEATHER = 6.0
MAX_RESULTANT = 0.85  # darüber ist die Fahrt praktisch eine Richtung

SUGGEST_MIN_CHANGE = 0.06
SUGGEST_RUN = 4  # ruhige Fenster je Seite, also gut eine Minute davor und danach
SUGGEST_MIN_T = 3.0  # Sprung in Standardfehlern, darunter ist es Rauschen

# Was ein Mensch auf dem Rad an CdA haben kann. Außerhalb hat der Fit etwas anderes
# erklärt als Luftwiderstand (meist ein Positionswechsel, den er für Wind hielt).
PLAUSIBLE_CDA = (0.15, 0.7)

DEFAULT_RIDER_KG = 75.0
DEFAULT_BIKE_KG = {
    "road": 8.5,
    "triathlon": 9.0,
    "gravel": 9.5,
    "cx": 9.0,
    "mtb": 13.0,
    "city": 16.0,
    "ebike_road": 12.5,
    "ebike_city": 25.0,
    "ebike_mtb": 24.0,
}
DEFAULT_BIKE_KG_OTHER = 12.0
CRR = {
    "road": 0.004,
    "triathlon": 0.004,
    "gravel": 0.006,
    "cx": 0.006,
    "mtb": 0.009,
    "city": 0.007,
    "ebike_road": 0.0045,
    "ebike_city": 0.007,
    "ebike_mtb": 0.009,
}
CRR_OTHER = 0.006

#: Feste Vorgaben für die Positionstaste, umbenennbar (Radcomputer-Einstellungen).
POSITION_NAMES = {
    "hoods": gettext_noop("Bremsgriffe"),
    "drops": gettext_noop("Unterlenker"),
    "tops": gettext_noop("Oberlenker"),
    "aerobars": gettext_noop("Aufleger"),
}
MAX_POSITIONS = 4
MAX_POSITION_NAME = 20
MAX_MARKERS = 500


# ── Eingaben ────────────────────────────────────────────────────────────────


@dataclass
class AeroInputs:
    times: list
    latlngs: list
    watts: list | None
    altitude: list | None
    velocity: list | None = None
    distance: list | None = None
    temp: list | None = None
    hourly: dict = field(default_factory=dict)
    start: datetime | None = None
    mass_kg: float = DEFAULT_RIDER_KG + DEFAULT_BIKE_KG_OTHER
    mass_assumed: bool = True
    crr: float = CRR_OTHER
    markers: list = field(default_factory=list)
    base_key: str | None = None
    names: dict = field(default_factory=dict)


def bike_mass_and_crr(bike) -> tuple[float, bool, float]:
    """Radgewicht (oder Vorgabe je Typ), ob es geschätzt ist, und Crr je Typ."""
    bike_type = getattr(bike, "bike_type", None) or "other"
    weight = getattr(bike, "weight_kg", None)
    if weight:
        return float(weight), False, CRR.get(bike_type, CRR_OTHER)
    return (
        DEFAULT_BIKE_KG.get(bike_type, DEFAULT_BIKE_KG_OTHER),
        True,
        CRR.get(bike_type, CRR_OTHER),
    )


def air_density(temp_c: float | None, altitude_m: float | None) -> float:
    """ρ aus Temperatur und Höhe (Druck nach Standardatmosphäre)."""
    t = (temp_c if temp_c is not None else 15.0) + 273.15
    h = altitude_m if altitude_m is not None else 0.0
    pressure = 101325.0 * (1 - 2.25577e-5 * h) ** 5.25588
    return pressure / (R_AIR * t)


def window_power_balance(
    power: float,
    speed: float,
    rho: float,
    mass_kg: float,
    crr: float,
    climb_m: float = 0.0,
    duration_s: float = 1.0,
    speed_start: float | None = None,
    speed_end: float | None = None,
    headwind: float = 0.0,
) -> tuple[float, float]:
    """
    `(y, x)` eines Fensters: `y` = Leistung in die Luft, `x` = ½·ρ·v_luft·|v_luft|·v.
    `CdA = y / x`. Diese Funktion hat ihr Gegenstück in `core/aero.ts`.
    """
    v_s = speed if speed_start is None else speed_start
    v_e = speed if speed_end is None else speed_end
    y = (
        power * ETA
        - crr * mass_kg * G * speed
        - mass_kg * G * climb_m / duration_s
        - mass_kg * (v_e * v_e - v_s * v_s) / (2 * duration_s)
    )
    v_air = speed + headwind
    x = 0.5 * rho * v_air * abs(v_air) * speed
    return y, x


# ── Fenster ─────────────────────────────────────────────────────────────────


@dataclass
class _Window:
    t0: float
    t1: float
    phi: float  # Kurs, Bogenmaß, 0 = Nord, im Uhrzeigersinn
    speed: float
    headwind: float  # Modellwind auf Fahrerhöhe, m/s, positiv = Gegenwind
    rho: float
    y: float
    x0: float
    power: float
    climb: float
    calm: bool
    key: str | None
    settled: bool


def _arr(values, n) -> np.ndarray | None:
    if not values or len(values) != n:
        return None
    return np.array([np.nan if v is None else float(v) for v in values], dtype=float)


def _cumulative_distance(latlngs) -> np.ndarray:
    dist = [0.0]
    for (lat1, lon1), (lat2, lon2) in zip(latlngs, latlngs[1:]):
        dist.append(dist[-1] + haversine_km(lat1, lon1, lat2, lon2) * 1000)
    return np.array(dist)


EDGE_S = 5


def _edge_speeds(t: np.ndarray, dist: np.ndarray, speed: float) -> tuple[float, float]:
    """
    Tempo am Anfang und Ende eines Fensters aus der Distanz der ersten und letzten
    ~5 s, wenn kein Tempo-Stream da ist (Radcomputer, viele GPX). Sonst bliebe die
    Beschleunigung unsichtbar und Anfahren sähe aus wie Luftwiderstand.
    """
    head = np.searchsorted(t, t[0] + EDGE_S)
    tail = np.searchsorted(t, t[-1] - EDGE_S, side="right") - 1
    if head <= 0 or tail >= len(t) - 1 or head >= len(t):
        return speed, speed
    v_start = (dist[head] - dist[0]) / (t[head] - t[0])
    v_end = (dist[-1] - dist[tail]) / (t[-1] - t[tail])
    return float(v_start), float(v_end)


def _position_at(markers: list, t0: float, t1: float) -> tuple[str | None, bool]:
    """Position des Fensters und ob es weit genug vom letzten Umsitzen weg ist."""
    key = None
    settled = True
    for marker in markers:
        t = marker["t"]
        if t <= t0:
            key = marker["key"]
        if t0 - SETTLE_S < t <= t1:
            settled = False
    return key, settled


def _windows(inp: AeroInputs) -> tuple[list[_Window], float]:
    n = len(inp.times)
    t = np.array(inp.times, dtype=float)
    watts = _arr(inp.watts, n)
    alt = _arr(inp.altitude, n)
    vel = _arr(inp.velocity, n)
    temp = _arr(inp.temp, n)
    dist = _arr(inp.distance, n)
    if dist is None or np.isnan(dist).mean() > 0.1:
        dist = _cumulative_distance(inp.latlngs)
    else:
        dist = np.fmax.accumulate(np.nan_to_num(dist, nan=0.0))

    epochs = hour_epochs(inp.hourly) if inp.hourly.get("time") else []
    start_epoch = inp.start.timestamp() if inp.start else None
    markers = sorted(inp.markers, key=lambda m: m["t"])

    windows: list[_Window] = []
    moving_s = 0.0
    for i in range(1, n):
        dt = t[i] - t[i - 1]
        if 0 < dt <= 10 and (dist[i] - dist[i - 1]) / dt > 1.0:
            moving_s += dt

    i = 0
    while i < n - 1:
        j = i
        while (
            j + 1 < n and t[j + 1] - t[i] <= WINDOW_S and t[j + 1] - t[j] <= MAX_GAP_S
        ):
            j += 1
        if j == i:
            i += 1
            continue
        duration = t[j] - t[i]
        sl = slice(i, j + 1)
        i = j + 1
        if duration < MIN_WINDOW_S or watts is None or alt is None:
            continue
        w = watts[sl]
        a = alt[sl]
        if np.isnan(w).mean() > 0.2 or np.isnan(a).all():
            continue
        span = dist[sl.stop - 1] - dist[sl.start]
        speed = span / duration
        if speed < 3.0:
            continue
        power = float(np.nanmean(w))
        a_valid = a[~np.isnan(a)]
        k = max(1, min(3, len(a_valid) // 3))
        climb = float(a_valid[-k:].mean() - a_valid[:k].mean())

        if vel is not None and not np.isnan(vel[sl]).all():
            v = vel[sl]
            v_start = float(np.nanmean(v[:3]))
            v_end = float(np.nanmean(v[-3:]))
        else:
            v_start, v_end = _edge_speeds(t[sl], dist[sl], speed)

        lat0, lon0 = inp.latlngs[sl.start]
        lat1, lon1 = inp.latlngs[sl.stop - 1]
        mid = (sl.start + sl.stop - 1) // 2
        latm, lonm = inp.latlngs[mid]
        heading = calculate_heading(lat0, lon0, lat1, lon1)
        turn = abs(
            (
                calculate_heading(latm, lonm, lat1, lon1)
                - calculate_heading(lat0, lon0, latm, lonm)
                + 180
            )
            % 360
            - 180
        )
        straight = haversine_km(lat0, lon0, lat1, lon1) * 1000 / span if span else 0

        t_mid = (t[sl.start] + t[sl.stop - 1]) / 2
        wx = (
            weather_at(inp.hourly, start_epoch + t_mid, epochs)
            if epochs and start_epoch is not None
            else {}
        )
        headwind = 0.0
        if wx.get("wind_speed") is not None and wx.get("wind_direction") is not None:
            headwind = (
                wx["wind_speed"]
                / 3.6
                * WIND_HEIGHT_FACTOR
                * math.cos(math.radians(wx["wind_direction"] - heading))
            )
        temp_c = (
            float(np.nanmean(temp[sl]))
            if temp is not None and not np.isnan(temp[sl]).all()
            else wx.get("temperature")
        )
        rho = air_density(temp_c, float(a_valid.mean()))
        y, x0 = window_power_balance(
            power,
            speed,
            rho,
            inp.mass_kg,
            inp.crr,
            climb_m=climb,
            duration_s=duration,
            speed_start=v_start,
            speed_end=v_end,
            headwind=headwind,
        )
        accel = abs(v_end - v_start) / duration
        coast = float((np.nan_to_num(w, nan=0.0) < COAST_WATTS).mean())
        key, settled = _position_at(markers, t[sl.start], t[sl.stop - 1])
        calm = (
            speed >= MIN_SPEED
            and power >= MIN_POWER
            and abs(climb / span) <= MAX_GRADE
            and accel <= MAX_ACCEL
            and turn <= MAX_TURN_DEG
            and straight >= MIN_STRAIGHTNESS
            and coast <= MAX_COAST_SHARE
            and y > 0
            and x0 > 0
            and settled
        )
        windows.append(
            _Window(
                t0=float(t[sl.start]),
                t1=float(t[sl.stop - 1]),
                phi=math.radians(heading),
                speed=speed,
                headwind=headwind,
                rho=rho,
                y=y,
                x0=x0,
                power=power,
                climb=climb,
                calm=calm,
                key=key,
                settled=settled,
            )
        )
    return windows, moving_s


# ── Vergleich innerhalb derselben Richtung ──────────────────────────────────


def _sector(phi: float) -> int:
    deg = math.degrees(phi) % 360
    return int(((deg + SECTOR_DEG / 2) % 360) // SECTOR_DEG)


def _group_cda(ws: list[_Window]) -> tuple[float, float]:
    """CdA als Verhältnis der Summen und sein relativer Standardfehler."""
    y = np.array([w.y for w in ws])
    x = np.array([w.x0 for w in ws])
    cda = float(y.sum() / x.sum())
    per = y / x
    rel_se = float(per.std(ddof=1) / per.mean() / math.sqrt(len(ws)))
    return cda, max(rel_se, MIN_REL_SE)


def _compare(calm: list[_Window], base: str | None, other: str | None) -> dict:
    """
    Verhältnis `other / base`, nur aus Fächern gleicher Richtung und Zeit. Fächer werden
    nach ihrer Unsicherheit gewichtet (inverse Varianz).
    """
    bins: dict[tuple[int, int], dict[str | None, list[_Window]]] = {}
    for w in calm:
        if w.key not in (base, other):
            continue
        cell = (_sector(w.phi), int(((w.t0 + w.t1) / 2) // TIME_BUCKET_S))
        bins.setdefault(cell, {}).setdefault(w.key, []).append(w)

    weights, ratios = [], []
    matched_s = 0.0
    for groups in bins.values():
        a, b = groups.get(base, []), groups.get(other, [])
        if len(a) < MIN_PER_GROUP or len(b) < MIN_PER_GROUP:
            continue
        cda_a, se_a = _group_cda(a)
        cda_b, se_b = _group_cda(b)
        ratio = cda_b / cda_a
        se = ratio * math.sqrt(se_a**2 + se_b**2)
        weights.append(1 / se**2)
        ratios.append(ratio)
        matched_s += sum(w.t1 - w.t0 for w in b)
    if not ratios:
        return {"status": "no_common_direction"}
    total = sum(weights)
    ratio = sum(w * r for w, r in zip(weights, ratios)) / total
    se = 1 / math.sqrt(total)
    return {
        "status": "ok",
        "ratio": ratio,
        "pct": round((ratio - 1) * 100, 1),
        "pct_range": round(1.96 * se * 100, 1),
        "bins": len(ratios),
        "matched_minutes": round(matched_s / 60, 1),
    }


# ── Windfehler und absoluter CdA ────────────────────────────────────────────


def _resultant(calm: list[_Window]) -> float:
    if not calm:
        return 1.0
    c = sum(math.cos(w.phi) for w in calm) / len(calm)
    s = sum(math.sin(w.phi) for w in calm) / len(calm)
    return math.hypot(c, s)


def _direction_diverse(ws: list[_Window], min_sectors: int = 2) -> bool:
    sectors: dict[int, int] = {}
    for w in ws:
        sectors[_sector(w.phi)] = sectors.get(_sector(w.phi), 0) + 1
    enough = sum(1 for n in sectors.values() if n >= MIN_PER_GROUP)
    return enough >= min_sectors and _resultant(ws) <= MAX_RESULTANT


def _fit(calm: list[_Window], has_weather: bool, min_sectors: int = 2) -> dict:
    """
    Je Position ein CdA und für die ganze Fahrt ein Windfehler `(a, b)` in m/s: der
    zusätzliche Gegenwind ist `a·cos φ + b·sin φ`. Für festes `(a, b)` ist CdA linear
    (Ausgleich durch den Ursprung), `(a, b)` sucht ein Gitter.
    """
    # Bestimmbar ist der Windfehler nur über eine Position, die selbst in mehreren
    # Richtungen gefahren wurde. Bremsgriffe nur hin und Unterlenker nur zurück ließe
    # jede Position ihren eigenen Windfehler schlucken: unendlich viele Lösungen.
    if not any(
        _direction_diverse([w for w in calm if w.key == key], min_sectors)
        for key in {w.key for w in calm}
    ):
        return {"status": "one_direction"}

    limit = GRID_LIMIT if has_weather else GRID_LIMIT_NO_WEATHER
    steps = np.arange(-limit, limit + GRID_STEP / 2, GRID_STEP)
    a, b = np.meshgrid(steps, steps, indexing="ij")
    a, b = a.ravel(), b.ravel()

    phi = np.array([w.phi for w in calm])
    v = np.array([w.speed for w in calm])
    h = np.array([w.headwind for w in calm])
    rho = np.array([w.rho for w in calm])
    y = np.array([w.y for w in calm])
    v_air = v + h + np.outer(a, np.cos(phi)) + np.outer(b, np.sin(phi))
    X = 0.5 * rho * v_air * np.abs(v_air) * v

    keys = sorted({w.key for w in calm}, key=lambda k: (k is None, k or ""))
    sse = np.full(len(a), float((y * y).sum()))
    per_key = {}
    for key in keys:
        idx = np.array([w.key == key for w in calm])
        sxy = X[:, idx] @ y[idx]
        sxx = (X[:, idx] ** 2).sum(axis=1)
        sxx = np.where(sxx > 0, sxx, np.nan)
        sse -= sxy * sxy / sxx
        per_key[key] = (sxy, sxx, int(idx.sum()))
    best = int(np.nanargmin(sse))
    on_edge = abs(a[best]) >= limit - 1e-9 or abs(b[best]) >= limit - 1e-9
    if on_edge:
        return {"status": "wind_unclear"}

    dof = max(1, len(calm) - len(keys) - 2)
    sigma2 = max(0.0, float(sse[best])) / dof
    cdas = {}
    for key, (sxy, sxx, count) in per_key.items():
        cda = float(sxy[best] / sxx[best])
        rel = math.sqrt(sigma2 / float(sxx[best])) / cda if cda > 0 else None
        cdas[key] = {
            "cda": round(cda, 3),
            "cda_range": round(1.96 * cda * rel, 3) if rel is not None else None,
        }
    return {
        "status": "ok",
        "a": float(a[best]),
        "b": float(b[best]),
        "cdas": cdas,
        "wind_error": {
            "speed_ms": round(math.hypot(a[best], b[best]), 2),
            "from_deg": round(math.degrees(math.atan2(b[best], a[best])) % 360),
        },
    }


# ── Umsitzen erkennen (Fahrten ohne Marken) ─────────────────────────────────


def _suggest_changes(calm: list[_Window]) -> list[dict]:
    """
    Sprünge im CdA von mindestens 6 %, die je vier ruhige Fenster davor und danach in
    derselben Richtung halten und mindestens drei Standardfehler groß sind. Ein Wechsel,
    der mit einer Richtungsänderung zusammenfällt, ist bewusst nicht dabei: dort ließe
    er sich vom Wind nicht unterscheiden. Nur ein Vorschlag, die Fahrt-Seite ordnet zu.
    """
    candidates: list[tuple[float, float, float]] = []  # (t-Wert, Zeit, Änderung)
    run: list[_Window] = []

    def scan(seq: list[_Window]):
        n = SUGGEST_RUN
        for k in range(n, len(seq) - n + 1):
            before = np.array([w.y / w.x0 for w in seq[k - n : k]])
            after = np.array([w.y / w.x0 for w in seq[k : k + n]])
            mb, ma = before.mean(), after.mean()
            se = math.sqrt(before.var(ddof=1) / n + after.var(ddof=1) / n)
            diff = ma - mb
            t_value = abs(diff) / se if se > 0 else math.inf
            if abs(diff) >= SUGGEST_MIN_CHANGE * mb and t_value >= SUGGEST_MIN_T:
                candidates.append((t_value, seq[k].t0, diff / mb))

    for w in calm:
        if run and (_sector(w.phi) != _sector(run[-1].phi) or w.t0 - run[-1].t1 > 120):
            scan(run)
            run = []
        run.append(w)
    scan(run)

    # Ein echter Sprung besteht die Prüfung an mehreren Stellen nacheinander; je
    # Häufung zählt die deutlichste.
    chosen: list[tuple[float, float]] = []
    gap = SUGGEST_RUN * WINDOW_S * 2
    for _size, t, change in sorted(candidates, reverse=True):
        if all(abs(t - other) > gap for other, _change in chosen):
            chosen.append((t, change))
    return [
        {"t": round(t), "change_pct": round(change * 100, 1)}
        for t, change in sorted(chosen)[:10]
    ]


# ── Strecke nach Position ───────────────────────────────────────────────────


def _position_track(inp: AeroInputs, names: dict) -> dict | None:
    if not inp.markers or len(inp.latlngs) < 2:
        return None
    markers = sorted(inp.markers, key=lambda m: m["t"])
    step = max(1, len(inp.latlngs) // 1500)
    features = []
    current_key, coords = None, []

    def flush():
        if current_key is not None and len(coords) >= 2:
            features.append(
                {
                    "type": "Feature",
                    "geometry": {"type": "LineString", "coordinates": coords},
                    "properties": {
                        "key": current_key,
                        "name": names.get(current_key, current_key),
                    },
                }
            )

    m = 0
    key = None
    for idx in range(0, len(inp.latlngs), step):
        t = inp.times[idx]
        while m < len(markers) and markers[m]["t"] <= t:
            key = markers[m]["key"]
            m += 1
        lat, lon = inp.latlngs[idx]
        if key != current_key:
            if coords:
                coords.append([lon, lat])
            flush()
            current_key, coords = key, []
        coords.append([lon, lat])
    flush()
    return {"type": "FeatureCollection", "features": features}


# ── Gesamtergebnis ──────────────────────────────────────────────────────────


def _status_only(status: str, inp: AeroInputs | None = None) -> dict:
    result: dict = {"version": VERSION, "status": status}
    if inp is not None:
        result.update(
            mass_kg=round(inp.mass_kg, 1), mass_assumed=inp.mass_assumed, crr=inp.crr
        )
    return result


def analyse(inp: AeroInputs) -> dict:
    """Die ganze Auswertung einer Fahrt als JSON-fähiges dict (siehe Moduldocstring)."""
    if len(inp.latlngs or []) < 2 or len(inp.times or []) != len(inp.latlngs):
        return _status_only("no_stream", inp)
    if not inp.watts or not any(w for w in inp.watts if w):
        return _status_only("no_power", inp)
    if not inp.altitude or all(a is None for a in inp.altitude):
        return _status_only("no_altitude", inp)

    names = {**POSITION_NAMES, **inp.names}
    for marker in inp.markers:
        if marker.get("name"):
            names.setdefault(marker["key"], marker["name"])

    windows, moving_s = _windows(inp)
    calm = [w for w in windows if w.calm]
    result = _status_only("ok", inp)
    has_weather = bool(inp.hourly.get("time") and inp.hourly.get("wind_speed_10m"))
    result.update(
        weather=has_weather,
        calm_windows=len(calm),
        calm_minutes=round(sum(w.t1 - w.t0 for w in calm) / 60, 1),
        moving_minutes=round(moving_s / 60, 1),
    )
    if len(calm) < MIN_CALM_WINDOWS:
        result["status"] = "too_few_segments"
        return result

    minutes: dict[str | None, float] = {}
    calm_minutes: dict[str | None, float] = {}
    for w in windows:
        minutes[w.key] = minutes.get(w.key, 0) + (w.t1 - w.t0) / 60
    for w in calm:
        calm_minutes[w.key] = calm_minutes.get(w.key, 0) + (w.t1 - w.t0) / 60

    keys = [k for k in calm_minutes]
    base = inp.base_key if inp.base_key in calm_minutes else None
    if base is None and any(k is not None for k in keys):
        base = max((k for k in keys if k is not None), key=lambda k: calm_minutes[k])
    # Ohne Marken bleibt `base` None: die ganze Fahrt ist eine Gruppe.

    suggestions = (
        _suggest_changes(sorted(calm, key=lambda w: w.t0)) if not inp.markers else []
    )
    if not inp.markers and suggestions:
        # Ohne Marken, aber mit erkannten Wechseln ist "eine Fahrt, ein CdA" falsch, und
        # ein Wechsel zugleich mit einer Kurve sähe für den Fit aus wie Wind.
        fit = {"status": "positions_unclear"}
    else:
        # Ohne Marken bleibt unbekannt, ob jemand an einer Kurve umgesessen hat. Bei
        # zwei Richtungen erklärte ein Windvektor das perfekt (der Wechsel verschwände im
        # Wind); erst ab drei Richtungen fiele er als Widerspruch auf.
        fit = _fit(calm, has_weather, min_sectors=2 if inp.markers else 3)
    if fit["status"] == "ok" and any(
        not PLAUSIBLE_CDA[0] <= c["cda"] <= PLAUSIBLE_CDA[1]
        for c in fit["cdas"].values()
    ):
        fit = {"status": "implausible"}
    result["fit_status"] = fit["status"]
    result["wind_error"] = fit.get("wind_error")
    cdas = fit.get("cdas", {})

    speeds = [w.speed for w in calm if w.key == base] or [w.speed for w in calm]
    rhos = [w.rho for w in calm if w.key == base] or [w.rho for w in calm]
    v_ref = float(np.median(speeds))
    rho_ref = float(np.median(rhos))
    base_cda_raw = _group_cda([w for w in calm if w.key == base] or calm)[0]
    base_cda = cdas.get(base, {}).get("cda") or base_cda_raw
    result["speed_ref_kmh"] = round(v_ref * 3.6, 1)

    positions = []
    for key in sorted(
        set(minutes) | set(calm_minutes), key=lambda k: (k != base, k is None, k or "")
    ):
        entry: dict = {
            "key": key,
            "name": names.get(key, key) if key else gettext_noop("Ohne Markierung"),
            "is_base": key == base,
            "minutes": round(minutes.get(key, 0), 1),
            "calm_minutes": round(calm_minutes.get(key, 0), 1),
            "cda": cdas.get(key, {}).get("cda"),
            "cda_range": cdas.get(key, {}).get("cda_range"),
            "comparison": None,
        }
        if key != base and key is not None and calm_minutes.get(key):
            comparison = _compare(calm, base, key)
            if comparison["status"] == "ok":
                ratio = comparison.pop("ratio")
                # Watt bei deinem Tempo; Zeit, wenn die ganze Fahrt so gefahren wäre
                # (bei gleicher Leistung skaliert v mit CdA^(-1/3)).
                comparison["watts"] = round(
                    0.5 * rho_ref * base_cda * (ratio - 1) * v_ref**3
                )
                comparison["time_s"] = round(moving_s * (1 - ratio ** (1 / 3)))
            entry["comparison"] = comparison
        positions.append(entry)
    result["base"] = (
        {"key": base, "name": names.get(base, base)} if base is not None else None
    )
    result["positions"] = positions
    result["cda"] = cdas.get(base, {}).get("cda")
    result["cda_range"] = cdas.get(base, {}).get("cda_range")

    if fit["status"] == "ok":
        air = roll = climb = 0.0
        for w in windows:
            cda = cdas.get(w.key, {}).get("cda") or base_cda
            v_air = w.speed + w.headwind + fit["a"] * math.cos(w.phi)
            v_air += fit["b"] * math.sin(w.phi)
            dt = w.t1 - w.t0
            air += max(0.0, cda * 0.5 * w.rho * v_air * abs(v_air) * w.speed) * dt
            roll += inp.crr * inp.mass_kg * G * w.speed * dt
            climb += max(0.0, inp.mass_kg * G * w.climb)
        total = air + roll + climb
        if total > 0:
            result["share"] = {
                "air": round(air / total * 100),
                "roll": round(roll / total * 100),
                "climb": round(climb / total * 100),
            }
        p_air = 0.5 * rho_ref * base_cda * v_ref**3
        p_roll = inp.crr * inp.mass_kg * G * v_ref
        result["at_speed"] = {
            "kmh": round(v_ref * 3.6, 1),
            "air_pct": round(p_air / (p_air + p_roll) * 100),
            "air_watts": round(p_air / ETA),
        }

    result["suggestions"] = suggestions
    result["position_track"] = _position_track(inp, names)
    return result


# ── Anbindung an Fahrt und Profil ───────────────────────────────────────────


def position_names(profile) -> tuple[dict, str | None]:
    """Namen aus den Radcomputer-Einstellungen und die Grundposition (erste der Liste)."""
    settings = getattr(profile, "radcomputer_settings", None)
    entries = list(getattr(settings, "aero_positions", None) or [])
    names = {e["key"]: e["name"] for e in entries if e.get("key") and e.get("name")}
    base = entries[0]["key"] if entries else "hoods"
    return names, base


def inputs_for_ride(ride, profile) -> AeroInputs | None:
    from .wind import hourly_from_weather_data

    stream = getattr(ride, "streams", None)
    if stream is None:
        return None
    bike_kg, bike_assumed, crr = bike_mass_and_crr(ride.bike)
    rider = getattr(profile, "rider_weight_kg", None)
    names, base = position_names(profile)
    return AeroInputs(
        times=stream.time_series or [],
        latlngs=stream.latlngs or [],
        watts=stream.watts,
        altitude=stream.altitude,
        velocity=stream.velocity,
        distance=stream.distance,
        temp=stream.temp,
        hourly=hourly_from_weather_data(ride.weather_data),
        start=ride.start_date,
        mass_kg=(rider or DEFAULT_RIDER_KG) + bike_kg,
        mass_assumed=rider is None or bike_assumed,
        crr=crr,
        markers=list(ride.aero_positions or []),
        base_key=base,
        names=names,
    )


def _cache_key(ride, inp: AeroInputs) -> str:
    weather = ride.weather_data or {}
    payload = {
        "v": VERSION,
        "m": round(inp.mass_kg, 1),
        "crr": inp.crr,
        "base": inp.base_key,
        "names": inp.names,
        "markers": inp.markers,
        "n": len(inp.times),
        "watts": inp.watts is not None,
        "alt": inp.altitude is not None,
        "wind": weather.get("wind_speed_10m"),
        "wdir": weather.get("wind_direction_10m"),
    }
    raw = json.dumps(payload, sort_keys=True, default=str).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def ride_aero(ride, profile, refresh: bool = False) -> dict:
    """Ergebnis für eine Fahrt, aus dem Cache an `Ride.aero_result`, solange die Eingaben gleich sind."""
    # Auf der Rolle gibt es keinen Luftwiderstand, auch nicht auf virtueller Strecke.
    inp = None if ride.indoor else inputs_for_ride(ride, profile)
    if inp is None:
        return _status_only("no_stream")
    key = _cache_key(ride, inp)
    cached = ride.aero_result or {}
    if not refresh and cached.get("key") == key:
        return cached
    result = {**analyse(inp), "key": key}
    ride.aero_result = result
    ride.save(update_fields=["aero_result"])
    return result


def localized(result: dict) -> dict:
    """
    Dieselbe Auswertung mit Positionsnamen in der Sprache der Anfrage. Gespeichert sind
    die deutschen Vorgaben; selbst vergebene Namen bleiben, wie sie sind.
    """

    def named(entry: dict) -> dict:
        return {**entry, "name": _(entry["name"])} if entry.get("name") else entry

    out = dict(result)
    if out.get("base"):
        out["base"] = named(out["base"])
    if out.get("positions"):
        out["positions"] = [named(entry) for entry in out["positions"]]
    return out


def validate_markers(value) -> list[dict]:
    """Form der Positionsmarken; geteilt von Import und PATCH. Wirft ValueError."""
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise ValueError(_("Erwartet eine Liste von Marken."))
    if len(value) > MAX_MARKERS:
        raise ValueError(_("Höchstens {max} Marken.").format(max=MAX_MARKERS))
    out = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError(_("Jede Marke braucht t und key."))
        t, key = item.get("t"), item.get("key")
        if not isinstance(t, (int, float)) or isinstance(t, bool) or t < 0:
            raise ValueError(_("t muss eine Sekundenzahl ab Start sein."))
        if key not in POSITION_NAMES:
            raise ValueError(_("Unbekannte Position."))
        name = item.get("name") or POSITION_NAMES[key]
        if not isinstance(name, str) or len(name.strip()) > MAX_POSITION_NAME:
            raise ValueError(
                _("Namen höchstens {max} Zeichen.").format(max=MAX_POSITION_NAME)
            )
        out.append({"t": round(float(t), 1), "key": key, "name": name.strip()})
    return sorted(out, key=lambda m: m["t"])
