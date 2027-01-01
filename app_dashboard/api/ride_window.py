"""
„Heute fahren?": das beste Zeitfenster der nächsten Tage.

Jede Stunde bekommt Punkte für das, was am Fahren stört: Regen, nasse Straße, Kälte, Wind,
Dunkelheit. Das beste Fenster ist das mit den wenigsten, so lang wie eine übliche Fahrt dieses
Nutzers. Danach wächst es in die Stunden daneben, solange die genauso gut sind: „zwischen 12
und 18 Uhr" ist ehrlicher als „um 13 Uhr", wenn der ganze Nachmittag gleich ist.

Was Glätte, Schnee, Gewitter oder Sturm ist, wird nie empfohlen, egal wie gut der Rest ist.

Gerechnet wird in Ortszeit ohne Zonenangabe, so wie Open-Meteo sie mit `timezone=auto`
liefert und wie `Ride.start_date` sie speichert (Ortszeit mit angehängtem UTC).

Dieses Modul rechnet nur. Sätze baut für die Startseite der Client, für die Nachricht am
Morgen `app_notifications/ride_tip.py`.

Datenschutz wie bei `forecast_weather.py`: Koordinaten nur mit Wetter-Einwilligung (prüft
`ride_window()`), auf 2 Nachkommastellen gerundet, nie geloggt.
"""

from __future__ import annotations

import logging
import math
import statistics
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import requests
from django.core.cache import cache
from django.utils import timezone

from .forecast_weather import (
    CACHE_SECONDS,
    COORD_DIGITS,
    HOURLY_FIELDS,
    OPEN_METEO_FORECAST,
    TIMEOUT_SECONDS,
    round_coord,
)
from .road_wetness import road_factor, road_water

if TYPE_CHECKING:
    from app_auth.models import Profile

logger = logging.getLogger(__name__)

HOUR = timedelta(hours=1)

#: Heute und die drei Tage danach. Weiter voraus ist die Stunde des Regens geraten.
FORECAST_DAYS = 4

# ── Wie lange und wann dieser Nutzer fährt ───────────────────────────────────────────────
DEFAULT_RIDE_HOURS = 2
MAX_RIDE_HOURS = 5
RIDES_FOR_DURATION = 20
HABIT_LOOKBACK_DAYS = 120
#: So viele Fahrten an Werktagen bzw. Wochenenden braucht es, um von Gewohnheit zu reden.
MIN_RIDES_FOR_HABIT = 5
#: Liegen die üblichen Startzeiten weiter auseinander, gibt es keine.
MAX_HABIT_SPREAD_HOURS = 5
#: Ohne Sonnenzeiten (Polartag, Polarnacht) gelten diese Stunden.
FALLBACK_DAYLIGHT = (8, 20)
#: So nah an Auf- und Untergang ist es noch hell genug.
TWILIGHT = timedelta(minutes=20)

# ── Punkte ───────────────────────────────────────────────────────────────────────────────
#: Bis hier ist ein Fenster gut, darüber geht es noch, ab `FAIR_LIMIT` lohnt es nicht.
GOOD_LIMIT = 1.0
FAIR_LIMIT = 3.2
#: Ab so vielen Punkten im Mittel nennt die App den Grund.
REASON_LIMIT = 0.45
#: Um so viel darf eine Stunde daneben schlechter sein und gehört noch zum Fenster.
EXTEND_TOLERANCE = 0.4

RAIN_FROM_MM = 0.1
COOL_BELOW_C = 5.0
HOT_ABOVE_C = 30.0
WINDY_ABOVE_KMH = 20.0
GUSTY_ABOVE_KMH = 50.0
#: Sturmböen (DWD): Äste brechen, seitlich erwischt es einen auf jeder Brücke.
STORM_GUSTS_KMH = 75.0
ICE_BELOW_C = 1.0

#: WMO-Codes, bei denen niemand losgeschickt wird.
FREEZING_RAIN_CODES = {56, 57, 66, 67}
SNOW_CODES = {71, 73, 75, 77, 85, 86}
THUNDER_CODES = {95, 96, 99}


@dataclass(frozen=True)
class Hour:
    """Eine Stunde ab `start`, mit allem, was für eine Fahrt darin zählt."""

    start: datetime
    temp_c: float
    rain_mm: float
    rain_probability: int | None
    wind_kmh: float
    gusts_kmh: float | None
    wind_deg: float | None
    code: int | None
    #: Wie nass die Straße zu Beginn ist, 0 bis 1.
    road: float
    dark: bool

    @property
    def end(self) -> datetime:
        return self.start + HOUR

    @property
    def blocker(self) -> str | None:
        """Was diese Stunde ausschließt, oder None."""
        if self.code in THUNDER_CODES:
            return "thunder"
        if self.code in FREEZING_RAIN_CODES:
            return "ice"
        if self.code in SNOW_CODES:
            return "snow"
        if self.gusts_kmh is not None and self.gusts_kmh >= STORM_GUSTS_KMH:
            return "storm"
        if self.temp_c <= ICE_BELOW_C and (self.road > 0 or self.is_wet):
            return "ice"
        return None

    @property
    def is_wet(self) -> bool:
        return self.rain_mm >= RAIN_FROM_MM

    @property
    def costs(self) -> dict[str, float]:
        """Störpunkte je Grund. 1 heißt spürbar, 3 heißt: eher nicht."""
        costs: dict[str, float] = {}
        if self.is_wet:
            costs["rain"] = 2.5 + min(self.rain_mm, 4.0)
        elif self.rain_probability and self.rain_probability > 20:
            costs["rain"] = (self.rain_probability - 20) / 25
        if self.road and not self.is_wet:
            costs["wet_road"] = 0.6 + 0.6 * self.road
        if self.temp_c < COOL_BELOW_C:
            costs["cold"] = (COOL_BELOW_C - self.temp_c) * 0.16
        elif self.temp_c > HOT_ABOVE_C:
            costs["heat"] = (self.temp_c - HOT_ABOVE_C) * 0.35
        wind = max(0.0, self.wind_kmh - WINDY_ABOVE_KMH) * 0.06
        gusts = max(0.0, (self.gusts_kmh or 0.0) - GUSTY_ABOVE_KMH) * 0.06
        if wind or gusts:
            costs["wind"] = max(wind, gusts)
        if self.dark:
            costs["dark"] = 0.5
        return costs

    @property
    def cost(self) -> float:
        return sum(self.costs.values())

    def as_dict(self) -> dict[str, Any]:
        return {
            "start": self.start.isoformat(timespec="minutes"),
            "temp_c": round(self.temp_c, 1),
            "rain_mm": round(self.rain_mm, 1),
            "rain_probability": self.rain_probability,
            "wind_kmh": round(self.wind_kmh, 1),
            "wind_deg": None if self.wind_deg is None else round(self.wind_deg),
            "blocker": self.blocker,
            "dark": self.dark,
        }


@dataclass(frozen=True)
class DayHours:
    day: date
    hours: list[Hour]
    sunrise: datetime | None
    sunset: datetime | None


@dataclass(frozen=True)
class Habit:
    """Wie lange dieser Nutzer fährt und wann er losfährt, getrennt nach Werktag und Wochenende."""

    ride_hours: int = DEFAULT_RIDE_HOURS
    #: (früheste, späteste) übliche Startstunde, spätestens ausgeschlossen.
    weekday: tuple[int, int] | None = None
    weekend: tuple[int, int] | None = None

    def starts(self, day: date) -> tuple[int, int] | None:
        return self.weekend if day.weekday() >= 5 else self.weekday

    def covers(self, start: datetime) -> bool:
        span = self.starts(start.date())
        return span is not None and span[0] <= start.hour < span[1] + self.ride_hours


@dataclass(frozen=True)
class Window:
    hours: list[Hour]
    by_habit: bool = False

    @property
    def start(self) -> datetime:
        return self.hours[0].start

    @property
    def end(self) -> datetime:
        return self.hours[-1].end

    @property
    def cost(self) -> float:
        return sum(hour.cost for hour in self.hours) / len(self.hours)

    @property
    def blocker(self) -> str | None:
        return next((hour.blocker for hour in self.hours if hour.blocker), None)

    @property
    def level(self) -> str:
        if self.blocker or self.cost > FAIR_LIMIT:
            return "poor"
        # Eine einzelne schlechte Stunde darf sich nicht im Mittel verstecken.
        if self.cost > GOOD_LIMIT or any(h.cost > FAIR_LIMIT for h in self.hours):
            return "fair"
        return "good"

    @property
    def reasons(self) -> list[str]:
        """Was stört, das Schlimmste zuerst."""
        if self.blocker:
            return [self.blocker]
        totals: dict[str, float] = {}
        for hour in self.hours:
            for reason, cost in hour.costs.items():
                totals[reason] = totals.get(reason, 0.0) + cost / len(self.hours)
        named = [r for r, cost in totals.items() if cost >= REASON_LIMIT]
        return sorted(named, key=lambda reason: -totals[reason])

    def as_dict(self) -> dict[str, Any]:
        temps = [hour.temp_c for hour in self.hours]
        gusts = [h.gusts_kmh for h in self.hours if h.gusts_kmh is not None]
        chances = [
            h.rain_probability for h in self.hours if h.rain_probability is not None
        ]
        direction = mean_direction(self.hours)
        return {
            "start": self.start.isoformat(timespec="minutes"),
            "end": self.end.isoformat(timespec="minutes"),
            "by_habit": self.by_habit,
            "reasons": self.reasons,
            "temp_min": round(min(temps), 1),
            "temp_max": round(max(temps), 1),
            "rain_mm": round(sum(hour.rain_mm for hour in self.hours), 1),
            "rain_probability": max(chances) if chances else None,
            "wind_kmh": round(
                sum(hour.wind_kmh for hour in self.hours) / len(self.hours), 1
            ),
            "gusts_kmh": round(max(gusts), 1) if gusts else None,
            "wind_deg": None if direction is None else round(direction) % 360,
            "dark": any(hour.dark for hour in self.hours),
        }


@dataclass(frozen=True)
class Outlook:
    """Die Antwort: ein Tag mit seinem Fenster, und falls der nichts taugt, der nächste gute."""

    now: datetime
    day: DayHours
    window: Window
    habit: Habit
    better: tuple[DayHours, Window] | None = None
    #: Nach dem heutigen Fenster ist es bis zum Ende der Vorhersage nicht mehr gut.
    last_chance: bool = False
    ridden_today: bool = False

    @property
    def is_today(self) -> bool:
        return self.day.day == self.now.date()

    def as_dict(self) -> dict[str, Any]:
        shown = [
            hour
            for hour in self.day.hours
            if not hour.dark
            or self.window.start <= hour.start < self.window.end
            or self.habit.covers(hour.start)
        ]
        # Ohne Lücke, auch wenn die Gewohnheit am Abend liegt und der Tag kurz ist.
        first, last = shown[0].start, shown[-1].start
        return {
            "now": self.now.isoformat(timespec="minutes"),
            "ride_hours": self.habit.ride_hours,
            "ridden_today": self.ridden_today,
            "last_chance": self.last_chance,
            "day": {
                "date": self.day.day.isoformat(),
                "level": self.window.level,
                "window": self.window.as_dict(),
                "sunrise": _stamp(self.day.sunrise),
                "sunset": _stamp(self.day.sunset),
                "hours": [
                    hour.as_dict()
                    for hour in self.day.hours
                    if first <= hour.start <= last
                ],
            },
            "better": (
                {
                    "date": self.better[0].day.isoformat(),
                    "level": self.better[1].level,
                    "window": self.better[1].as_dict(),
                }
                if self.better
                else None
            ),
        }


def _stamp(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat(timespec="minutes")


def mean_direction(hours: Iterable[Hour]) -> float | None:
    """Mittlere Windrichtung, kräftiger Wind zählt mehr. None, wenn er sich aufhebt."""
    east = north = total = 0.0
    for hour in hours:
        if hour.wind_deg is None:
            continue
        east += hour.wind_kmh * math.sin(math.radians(hour.wind_deg))
        north += hour.wind_kmh * math.cos(math.radians(hour.wind_deg))
        total += hour.wind_kmh
    # Dreht der Wind im Fenster, gibt es keine Richtung, auf die man bauen kann.
    if not total or math.hypot(east, north) / total < 0.6:
        return None
    return math.degrees(math.atan2(east, north)) % 360


# ── Aus der Antwort von Open-Meteo ───────────────────────────────────────────────────────


def _mean(*values: float | None) -> float | None:
    known = [value for value in values if value is not None]
    return sum(known) / len(known) if known else None


def build_days(payload: dict) -> list[DayHours]:
    """
    Stunden je Tag. Regen, Risiko und Wettercode stehen bei Open-Meteo am **Ende** der
    Stunde, für die sie gelten; Temperatur und Wind sind Augenblickswerte. Die Stunde von
    14 bis 15 Uhr nimmt also den Regen von 15 Uhr und das Mittel der Temperaturen.
    """
    hourly = payload.get("hourly") or {}
    stamps = hourly.get("time") or []
    rows = [
        {
            name: values[index] if index < len(values) else None
            for name in HOURLY_FIELDS
            for values in [hourly.get(name) or []]
        }
        for index in range(len(stamps))
    ]
    films = road_water(rows)

    sun: dict[date, tuple[datetime, datetime]] = {}
    daily = payload.get("daily") or {}
    for day, rise, fall in zip(
        daily.get("time") or [], daily.get("sunrise") or [], daily.get("sunset") or []
    ):
        rises, sets = datetime.fromisoformat(rise), datetime.fromisoformat(fall)
        # Polartag und Polarnacht meldet Open-Meteo mit gleichen oder leeren Zeiten.
        if sets - rises > HOUR:
            sun[date.fromisoformat(day)] = (rises, sets)

    days: dict[date, list[Hour]] = {}
    for index in range(len(stamps) - 1):
        now, then = rows[index], rows[index + 1]
        temp = _mean(now["temperature_2m"], then["temperature_2m"])
        wind = _mean(now["wind_speed_10m"], then["wind_speed_10m"])
        if temp is None or wind is None or then["precipitation"] is None:
            continue
        start = datetime.fromisoformat(stamps[index])
        rises, sets = sun.get(start.date(), (None, None))
        if rises is None or sets is None:
            dark = not FALLBACK_DAYLIGHT[0] <= start.hour < FALLBACK_DAYLIGHT[1]
        else:
            dark = start < rises - TWILIGHT or start + HOUR > sets + TWILIGHT
        code = then["weather_code"]
        days.setdefault(start.date(), []).append(
            Hour(
                start=start,
                temp_c=temp,
                rain_mm=then["precipitation"],
                rain_probability=then["precipitation_probability"],
                wind_kmh=wind,
                gusts_kmh=then["wind_gusts_10m"],
                wind_deg=now["wind_direction_10m"],
                code=None if code is None else int(code),
                road=min(1.0, road_factor(films[index]) * 2),
                dark=dark,
            )
        )
    return [
        DayHours(day, hours, *sun.get(day, (None, None))) for day, hours in days.items()
    ]


# ── Das Fenster ──────────────────────────────────────────────────────────────────────────


def _runs(hours: list[Hour], length: int) -> Iterable[list[Hour]]:
    """Alle lückenlosen Abschnitte dieser Länge."""
    for first in range(len(hours) - length + 1):
        run = hours[first : first + length]
        if run[-1].start - run[0].start == HOUR * (length - 1):
            yield run


def _best(hours: list[Hour], length: int, by_habit: bool) -> Window | None:
    windows = [Window(run, by_habit) for run in _runs(hours, length)]
    if not windows:
        return None
    # Erst ohne Ausschluss, dann nach Punkten, bei Gleichstand das frühere.
    return min(windows, key=lambda w: (w.blocker is not None, round(w.cost, 2)))


def _extend(window: Window, hours: list[Hour]) -> Window:
    """Nimmt die Stunden daneben dazu, solange sie so gut sind wie das Fenster."""
    limit = window.cost + EXTEND_TOLERANCE
    if window.level == "good":
        limit = min(limit, GOOD_LIMIT)
    by_start = {hour.start: hour for hour in hours}
    picked = list(window.hours)

    def fits(start: datetime) -> Hour | None:
        hour = by_start.get(start)
        return hour if hour and not hour.blocker and hour.cost <= limit else None

    while hour := fits(picked[-1].end):
        picked.append(hour)
    while hour := fits(picked[0].start - HOUR):
        picked.insert(0, hour)
    return Window(picked, window.by_habit)


def best_window(
    day: DayHours, habit: Habit, not_before: datetime | None = None
) -> Window | None:
    """
    Das beste Fenster des Tages, oder None, wenn die Zeit nicht mehr reicht.

    Wer werktags immer um 17 Uhr fährt, sitzt um 11 Uhr im Büro: gibt es übliche
    Startzeiten, zählen zuerst sie, auch im Dunkeln. Erst wenn dort nichts geht, sucht die
    App im restlichen Tag.
    """
    hours = [h for h in day.hours if not_before is None or h.start >= not_before]
    usual = [hour for hour in hours if habit.covers(hour.start)]
    light = [hour for hour in hours if not hour.dark]

    found = _best(usual, habit.ride_hours, by_habit=True)
    if found is None or found.level == "poor":
        # Der Tag ist kürzer als die übliche Runde: dann eben eine kürzere.
        length = min(habit.ride_hours, len(light)) or habit.ride_hours
        anytime = _best(light, length, by_habit=False)
        if anytime and (found is None or anytime.level != "poor"):
            found = anytime
    if found is None:
        return None
    return _extend(found, usual if found.by_habit else light)


def _usable_from(now: datetime) -> datetime:
    """Eine angefangene Stunde zählt noch mit, wenn mindestens die Hälfte übrig ist."""
    hour = now.replace(minute=0, second=0, microsecond=0)
    return hour if now.minute < 30 else hour + HOUR


def outlook(
    days: list[DayHours], habit: Habit, now: datetime, ridden_today: bool = False
) -> Outlook | None:
    """
    Welcher Tag gezeigt wird: heute, solange noch eine Fahrt hineinpasst und keine gemacht
    ist, sonst morgen.
    """
    upcoming: list[tuple[DayHours, Window]] = []
    for day in days:
        if day.day < now.date() or (ridden_today and day.day == now.date()):
            continue
        window = best_window(
            day, habit, _usable_from(now) if day.day == now.date() else None
        )
        if window is not None:
            upcoming.append((day, window))
    if not upcoming:
        return None

    (day, window), rest = upcoming[0], upcoming[1:]
    good = next(((d, w) for d, w in rest if w.level == "good"), None)
    return Outlook(
        now=now,
        day=day,
        window=window,
        habit=habit,
        better=good if window.level != "good" else None,
        last_chance=window.level == "good" and len(rest) > 1 and good is None,
        ridden_today=ridden_today,
    )


# ── Gewohnheit aus den Fahrten ───────────────────────────────────────────────────────────


def _usual_starts(starts: list[datetime]) -> tuple[int, int] | None:
    if len(starts) < MIN_RIDES_FOR_HABIT:
        return None
    hours = sorted(start.hour + start.minute / 60 for start in starts)
    # Die frühesten und spätesten 20 % sind Ausnahmen.
    cut = round(len(hours) * 0.2)
    typical = hours[cut : len(hours) - cut]
    if typical[-1] - typical[0] > MAX_HABIT_SPREAD_HOURS:
        return None
    return math.floor(typical[0]), math.floor(typical[-1]) + 1


def habit_from(rides: list[tuple[datetime, int | None]], today: date) -> Habit:
    """`rides`: Start (Ortszeit) und Dauer in Sekunden, neueste zuerst."""
    durations = [seconds for _, seconds in rides[:RIDES_FOR_DURATION] if seconds]
    hours = DEFAULT_RIDE_HOURS
    if len(durations) >= MIN_RIDES_FOR_HABIT:
        hours = round(statistics.median(durations) / 3600)
    since = today - timedelta(days=HABIT_LOOKBACK_DAYS)
    recent = [start for start, _ in rides if start.date() >= since]
    return Habit(
        ride_hours=min(MAX_RIDE_HOURS, max(1, hours)),
        weekday=_usual_starts([s for s in recent if s.weekday() < 5]),
        weekend=_usual_starts([s for s in recent if s.weekday() >= 5]),
    )


# ── Netz und Datenbank ───────────────────────────────────────────────────────────────────


def fetch_hours(lat: float, lon: float) -> dict | None:
    """Gestern (für die nasse Straße) bis in drei Tagen. None bei Ausfall."""
    lat, lon = round_coord(lat), round_coord(lon)
    # Der Tag im Schlüssel, damit die Antwort von gestern nicht über Mitternacht gilt.
    key = (
        f"ride-window:{lat:.{COORD_DIGITS}f}:{lon:.{COORD_DIGITS}f}:"
        f"{timezone.now():%Y%m%d}"
    )
    cached = cache.get(key)
    if cached is not None:
        return cached
    try:
        res = requests.get(
            OPEN_METEO_FORECAST,
            params={
                "latitude": lat,
                "longitude": lon,
                "hourly": ",".join(HOURLY_FIELDS),
                "daily": "sunrise,sunset",
                "wind_speed_unit": "kmh",
                "timezone": "auto",
                "past_days": 1,
                "forecast_days": FORECAST_DAYS,
            },
            timeout=TIMEOUT_SECONDS,
        )
        res.raise_for_status()
        body = res.json()
        payload = {name: body[name] for name in ("timezone", "hourly", "daily")}
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        # Keine Koordinaten im Log, nur die Art des Fehlers.
        logger.warning(
            "Open-Meteo (Fahrfenster) fehlgeschlagen: %s", type(exc).__name__
        )
        return None
    cache.set(key, payload, CACHE_SECONDS)
    return payload


@dataclass(frozen=True)
class RideWindow:
    """`status` sagt, warum es keine Antwort gibt; dieselben Wörter wie `ride_day_weather()`."""

    status: str
    outlook: Outlook | None = None
    #: Start und Dauer der letzten Fahrten, neueste zuerst.
    rides: list[tuple[datetime, int | None]] = field(default_factory=list)


def ride_window(profile: Profile, now: datetime | None = None) -> RideWindow:
    """`now` nur für Tests: der Augenblick mit Zeitzone."""
    from app_auth.consent import has_weather_consent
    from app_dashboard.models import Ride

    if not has_weather_consent(profile):
        return RideWindow("consent_required")

    outside = Ride.objects.filter(
        athlete=profile, start_date__isnull=False, indoor=""
    ).order_by("-start_date")
    # Ort ist der Start der letzten Fahrt: ein Wohnort ist nirgends gespeichert.
    place = (
        outside.filter(start_latlng__isnull=False)
        .values_list("start_latlng", flat=True)
        .first()
    )
    if place is None:
        return RideWindow("no_location")

    payload = fetch_hours(place.y, place.x)
    if payload is None:
        return RideWindow("unavailable")

    moment = now or timezone.now()
    local = moment.astimezone(ZoneInfo(payload["timezone"])).replace(tzinfo=None)
    since = datetime.combine(
        local.date() - timedelta(days=HABIT_LOOKBACK_DAYS), time.min, moment.tzinfo
    )
    rides = [
        (start.replace(tzinfo=None), moving or elapsed)
        for start, moving, elapsed in outside.filter(start_date__gte=since).values_list(
            "start_date", "moving_time", "elapsed_time"
        )
    ]
    found = outlook(
        build_days(payload),
        habit_from(rides, local.date()),
        local,
        ridden_today=bool(rides) and rides[0][0].date() == local.date(),
    )
    if found is None:
        return RideWindow("unavailable", rides=rides)
    return RideWindow("ok", found, rides)
