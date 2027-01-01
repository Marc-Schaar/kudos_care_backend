"""
Wie nass war es für das Rad: die einzige Quelle für den Regenfaktor des Verschleißes.

`ride_rain.py` beantwortet „wie viel Regen fiel während der Fahrt" (Anzeige, Karte,
KI-Texte). Für den Verschleiß zählt etwas anderes: **ob die Straße nass war.** Spritzwasser
und Schmutz auf Kette und Belägen gibt es schon bei Niesel, und noch eine Stunde nach dem
Schauer, wenn kein Tropfen mehr fällt. Mit der Regenmenge wächst der Schaden danach nur noch
wenig. Deshalb rechnet der Verschleiß nicht mehr linear in mm/h, sondern in Stufen, gewichtet
mit dem Anteil der Fahrt, der nass war.

Der Straßenzustand ist ein Wasserfilm in mm (`water_mm`), der in Viertelstunden-Schritten
fortgeschrieben wird: Regen füllt ihn (überschüssiges Wasser läuft ab, `ROAD_WATER_MAX_MM`),
Verdunstung leert ihn. Die Verdunstung kommt aus einer vereinfachten Penman-Rechnung:

- Sonne (`shortwave_radiation`, W/m²): Energie, die Wasser verdampft.
- Temperatur + Luftfeuchte: wie viel Wasser die Luft noch aufnehmen kann
  (Sättigungsdefizit).
- Wind: wie schnell die feuchte Luft über der Straße ausgetauscht wird.

Größenordnung: ein Sommerschauer ist bei Sonne nach 30-60 Minuten weg, eine nasse Straße an
einem trüben Novembermorgen bleibt den halben Tag nass. Beides deckt sich mit der Erfahrung,
gemessen ist es nicht — die Konstanten sind Startwerte wie die Sensitivitäten.

Gerechnet wird ab `LOOKBACK_HOURS` vor der Fahrt (`weather_data["before"]`), damit ein Guss
kurz vor dem Losfahren zählt. Altfahrten ohne diesen Block starten mit trockener Straße,
bis `recompute_wind` gelaufen ist. Fehlen Sonne/Luftfeuchte, wird vorsichtig gerechnet
(keine Sonne, feuchte Luft): eher zu lange nass als zu früh trocken.
"""

import math
from datetime import datetime, timedelta

from .ride_rain import HOUR, QUARTER_HOUR, _overlap_seconds, to_aware

#: So weit vor dem Start wird das Wetter mitgespeichert und der Wasserfilm aufgebaut.
LOOKBACK_HOURS = 12

#: Spalten, die die Verdunstung braucht, zusätzlich zu Regen/Temperatur/Wind.
DRYING_FIELDS = ("shortwave_radiation", "relative_humidity_2m")
#: Alles, was im `before`-Block gespeichert wird.
BEFORE_FIELDS = (
    "time",
    "precipitation",
    "temperature_2m",
    "wind_speed_10m",
    *DRYING_FIELDS,
)

# ── Regen während der Fahrt: Stufen statt linearer Menge ─────────────────────────────────
#: Darunter gilt eine Viertelstunde als trocken (Messrauschen, ein paar Tropfen).
RAIN_MIN_MM_H = 0.1
#: (Obergrenze mm/h exklusiv, Faktor). Grenzen angelehnt an die DWD-Einteilung
#: leicht/mäßig/stark; der letzte Eintrag gilt für alles darüber.
RAIN_TIERS: tuple[tuple[float, float], ...] = (
    (1.0, 1.0),  # Niesel, leichter Regen: Straße nass, Spritzwasser
    (4.0, 1.5),  # mäßiger Regen: Schmutz wird in Kette/Beläge gespült
    (math.inf, 2.0),  # starker Regen
)

# ── Nasse Straße ohne Regen ──────────────────────────────────────────────────────────────
#: Mehr Wasser hält eine Straße nicht, der Rest läuft ab.
ROAD_WATER_MAX_MM = 1.0
#: Ab diesem Film zählt die Straße voll als nass (Pfützen, Spritzwasser).
ROAD_WATER_SOAKED_MM = 0.3
#: Darunter gilt die Straße als trocken.
ROAD_WATER_DAMP_MM = 0.02
#: Faktor einer voll nassen Straße ohne Regen, relativ zu leichtem Regen (1.0).
ROAD_WET_FACTOR = 0.5

# ── Verdunstung ──────────────────────────────────────────────────────────────────────────
#: mm/h je W/m²: 1 W/m² = 0.0036 MJ/m²h, Verdampfungswärme 2.45 MJ/kg -> 0.00147;
#: davon kommt rund zwei Drittel beim Wasser an (Rest: Asphalt, Abstrahlung).
RADIATION_MM_H_PER_W = 0.001
#: Penman-Windfunktion 0.26·(1 + 0.54·u₂) mm/(Tag·hPa), umgerechnet auf mm/(h·kPa).
WIND_FUNCTION_BASE = 0.108
WIND_FUNCTION_SLOPE = 0.54
#: Wind in 10 m -> 2 m Höhe (logarithmisches Profil, FAO-56: 4.87/ln(67.8·10 − 5.42)).
WIND_10M_TO_2M = 0.748
#: Annahmen für fehlende Werte: feuchte Luft, keine Sonne.
DEFAULT_HUMIDITY_PCT = 85.0
#: Abtrocknen, das in keiner Wetterzahl steht: Versickern, Verkehr, Gefälle.
MIN_DRYING_MM_H = 0.03


def rain_tier(rate_mm_h: float | None) -> float:
    """Faktor für eine Regenrate in mm/h. 0 unterhalb von `RAIN_MIN_MM_H`."""
    if rate_mm_h is None or rate_mm_h < RAIN_MIN_MM_H:
        return 0.0
    for upper, factor in RAIN_TIERS:
        if rate_mm_h < upper:
            return factor
    return RAIN_TIERS[-1][1]


def road_factor(water_mm: float) -> float:
    """Faktor einer nassen Straße, auf der es gerade nicht regnet."""
    if water_mm < ROAD_WATER_DAMP_MM:
        return 0.0
    return ROAD_WET_FACTOR * min(1.0, water_mm / ROAD_WATER_SOAKED_MM)


def saturation_vapour_pressure_kpa(temp_c: float) -> float:
    """Magnus-Formel (FAO-56, Gl. 11)."""
    return 0.6108 * math.exp(17.27 * temp_c / (temp_c + 237.3))


def evaporation_mm_h(
    temp_c: float | None,
    wind_kmh: float | None,
    radiation_w_m2: float | None,
    humidity_pct: float | None,
) -> float:
    """Wie schnell eine nasse Straße abtrocknet, in mm/h."""
    radiation = max(0.0, radiation_w_m2 or 0.0) * RADIATION_MM_H_PER_W
    if temp_c is None:
        return max(MIN_DRYING_MM_H, radiation)

    humidity = DEFAULT_HUMIDITY_PCT if humidity_pct is None else humidity_pct
    deficit = saturation_vapour_pressure_kpa(temp_c) * max(0.0, 1.0 - humidity / 100)
    wind_2m = max(0.0, wind_kmh or 0.0) / 3.6 * WIND_10M_TO_2M
    aerodynamic = WIND_FUNCTION_BASE * (1.0 + WIND_FUNCTION_SLOPE * wind_2m) * deficit
    return max(MIN_DRYING_MM_H, radiation + aerodynamic)


def _hours(weather_data: dict) -> dict[datetime, dict]:
    """Stundenwerte aus `before` und dem Fahrtfenster, Schlüssel = Ende der Stunde."""
    hours: dict[datetime, dict] = {}
    for block in (weather_data.get("before") or {}, weather_data):
        times = block.get("time") or []
        for index, label in enumerate(times):
            hour_end = to_aware(label)
            if hour_end is None:
                continue
            row = {}
            for field in ("precipitation", "temperature_2m", "wind_speed_10m"):
                row[field] = _at(block.get(field), index)
            for field in DRYING_FIELDS:
                row[field] = _at(block.get(field), index)
            hours[hour_end] = row
    return hours


def _at(values, index: int):
    if not values or index >= len(values):
        return None
    return values[index]


def _hour_evaporation(row: dict | None) -> float:
    row = row or {}
    return evaporation_mm_h(
        row.get("temperature_2m"),
        row.get("wind_speed_10m"),
        row.get("shortwave_radiation"),
        row.get("relative_humidity_2m"),
    )


def _step(water_mm: float, rate_mm_h: float | None, evaporation: float) -> float:
    """Eine Viertelstunde: erst Regen drauf (Überschuss läuft ab), dann Verdunstung."""
    water_mm = min(ROAD_WATER_MAX_MM, water_mm + max(0.0, rate_mm_h or 0.0) / 4)
    return max(0.0, water_mm - evaporation / 4)


def road_water(rows: list[dict]) -> list[float]:
    """
    Der Wasserfilm am Ende jeder Stunde, für eine lückenlose Reihe von Stundenwerten.
    Open-Meteo nennt zu jedem Zeitstempel den Regen der Stunde **davor**, genau so wird hier
    fortgeschrieben.
    """
    water = 0.0
    films = []
    for row in rows:
        evaporation = _hour_evaporation(row)
        for _quarter in range(4):
            water = _step(water, row.get("precipitation"), evaporation)
        films.append(water)
    return films


def _quarter_factor(rate_mm_h: float | None, water_mm: float) -> float:
    return max(rain_tier(rate_mm_h), road_factor(water_mm))


def ride_wetness(
    weather_data: dict | None, start_date=None, elapsed_time: int | None = None
) -> dict | None:
    """
    Regenfaktor einer Fahrt: zeitgewichteter Mittelwert aus Regenstufe bzw. Straßennässe je
    Viertelstunde. `None`, wenn für die Fahrt keine Regenwerte vorliegen.

    Gibt `{"rain_factor", "wet_share", "road_water_at_start_mm"}` zurück. `wet_share` ist
    der Anteil der Fahrzeit mit Regen oder nasser Straße.

    Ohne Fahrtzeiten (Vorhersage eines Fahrtages) zählt jede Stunde des Blocks gleich.
    """
    data = weather_data or {}
    if not [v for v in data.get("precipitation") or [] if v is not None]:
        return None

    start = to_aware(start_date)
    if start is None or not elapsed_time:
        return _wetness_by_hour(data)

    hours = _hours(data)
    if not hours:
        return None
    end = start + timedelta(seconds=elapsed_time)

    ride_rain = data.get("ride_rain") or {}
    quarter_rates = {
        to_aware(label): rate
        for label, rate in zip(
            ride_rain.get("time") or [], ride_rain.get("precipitation") or []
        )
    }

    water = 0.0
    water_at_start = None
    weighted = 0.0
    wet_seconds = 0.0
    covered = 0.0
    known_rain = False

    quarter_end = min(hours) - HOUR + QUARTER_HOUR
    while quarter_end - QUARTER_HOUR < end:
        row = hours.get(_hour_end(quarter_end))
        overlap = _overlap_seconds(quarter_end - QUARTER_HOUR, quarter_end, start, end)
        rate = None
        if overlap > 0:
            rate = quarter_rates.get(quarter_end)
        if rate is None and row is not None:
            rate = row.get("precipitation")

        if water_at_start is None and quarter_end > start:
            water_at_start = water
        water = _step(water, rate, _hour_evaporation(row))

        if overlap > 0:
            known_rain = known_rain or rate is not None
            factor = _quarter_factor(rate, water)
            weighted += factor * overlap
            covered += overlap
            if factor > 0:
                wet_seconds += overlap
        quarter_end += QUARTER_HOUR

    if not covered or not known_rain:
        return None
    return {
        "rain_factor": weighted / covered,
        "wet_share": wet_seconds / covered,
        "road_water_at_start_mm": round(water_at_start or 0.0, 3),
    }


def _hour_end(quarter_end: datetime) -> datetime:
    """Die Stunde, in der eine Viertelstunde liegt, benannt nach ihrem Ende."""
    floored = quarter_end.replace(minute=0, second=0, microsecond=0)
    return floored if floored == quarter_end else floored + HOUR


def _wetness_by_hour(data: dict) -> dict:
    water = 0.0
    before = data.get("before") or {}
    for index, rate in enumerate(before.get("precipitation") or []):
        row = {field: _at(before.get(field), index) for field in BEFORE_FIELDS}
        for _ in range(4):
            water = _step(water, rate, _hour_evaporation(row))
    water_at_start = water

    factors = []
    for index, rate in enumerate(data.get("precipitation") or []):
        row = {field: _at(data.get(field), index) for field in BEFORE_FIELDS}
        for _ in range(4):
            water = _step(water, rate, _hour_evaporation(row))
            factors.append(_quarter_factor(rate, water))
    return {
        "rain_factor": sum(factors) / len(factors),
        "wet_share": sum(1 for f in factors if f > 0) / len(factors),
        "road_water_at_start_mm": round(water_at_start, 3),
    }
