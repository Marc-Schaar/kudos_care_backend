"""
Aufbereitung der Verschleißdaten für die Mails.

Die Templates sollen nichts rechnen: alles, was eine Zeile zeigt (Zahl, nach der man
handelt, Herleitung, Balkenbreite, Statusform), entsteht hier. Die Regel für "noch
709 km" / "863 km drüber" ist bewusst dieselbe wie `partRemaining()` im Frontend
(`app-maintenance/shared/utils/utils.ts`) — App und Mail müssen dieselbe Zahl nennen,
sonst glaubt man keiner von beiden. Ändert sich die Regel dort, hier nachziehen.

Sprache und Einheiten sind die des Empfängers: wer diese Funktionen aufruft, steht in
`with reader(profile):` (core/region.py).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from core.region import (
    days,
    distance,
    distance_unit,
    in_distance_unit,
    number,
    rain,
    speed,
    temperature,
    weekday_and_date,
)

# Form + Farbe wie in der App (`.g-dot`): Kreis ok, Dreieck warn, Raute critical,
# Ring unbekannt. In Mails gibt es kein verlässliches SVG, daher Zeichen.
STATUS_SHAPES = {"critical": "◆", "warn": "▲", "ok": "●", "unknown": "○"}
_STATUS_ORDER = {"critical": 0, "warn": 1, "ok": 2, "unknown": 3}


def _distance_to_limit(used: float, limit: float, unit: str) -> str:
    if unit == "km":
        # Erst umrechnen, dann runden: „noch 0 mi“ soll es so wenig geben wie „noch 0 km“.
        left = round(in_distance_unit(limit - used))
        label = f"{number(abs(left))} {distance_unit()}"
    else:
        left = round(limit - used)
        label = days(abs(left))
    if left == 0:
        return _("jetzt fällig")
    if left > 0:
        return _("noch {distance}").format(distance=label)
    return _("{distance} drüber").format(distance=label)


def _used_of_limit(used: float, limit: float, unit: str) -> str:
    """`1.063 von 2.000 km` oder `120 von 730 Tagen`."""
    if unit == "km":
        return _("{used} von {limit}").format(
            used=number(in_distance_unit(used)), limit=distance(limit)
        )
    return _("{used} von {limit} Tagen").format(used=number(used), limit=number(limit))


@dataclass(frozen=True)
class WearLine:
    """Eine Zeile im Werkstattzettel: ein Teil, wie weit es ist, und warum."""

    name: str
    part: str
    status: str
    remaining: str
    detail: str
    ratio: float | None

    @property
    def shape(self) -> str:
        return STATUS_SHAPES.get(self.status, STATUS_SHAPES["unknown"])

    @property
    def bar_pct(self) -> int | None:
        """Gefüllter Anteil des Balkens. Über der Grenze ist er voll, die Zahl erzählt den Rest."""
        if self.ratio is None:
            return None
        return max(3, min(100, round(self.ratio * 100)))

    @property
    def rest_pct(self) -> int:
        return 100 - (self.bar_pct or 0)


def wear_line(name: str, component: Any, wear: dict) -> WearLine:
    """
    Baut die Zeile aus dem Ergebnis von `compute_wear()`. Die Zahl ist `wear_basis`, also
    die Achse, die den Status bestimmt hat: nach einer Prüfung ab der Prüfung gezählt,
    bei der Vorhersage schon auf die nächste Fahrt projiziert. Gleiche Darstellung wie
    `partRemaining()`/`partDetail()` im Frontend.
    """
    basis = wear.get("wear_basis")
    if basis is None:
        wear_km = wear.get("wear_km") or 0.0
        remaining, ratio = "", None
        detail = distance(wear_km) if wear_km else ""
    else:
        used, limit = basis["used"], basis["limit"]
        remaining = _distance_to_limit(used, limit, basis["unit"])
        detail = _used_of_limit(used, limit, basis["unit"])
        if basis["weather"]:
            detail += " " + _("mit Wetteraufschlag")
        if basis["since_check"]:
            detail += " " + _("seit der Prüfung")
        ratio = used / limit

    return WearLine(
        name=name,
        part=(getattr(component, "label", "") or "").strip(),
        status=wear.get("warn_status_overall", "unknown"),
        remaining=remaining,
        detail=detail,
        ratio=ratio,
    )


def interval_line(interval: Any, due: dict) -> WearLine:
    """
    Zeile für ein Pflege-Intervall aus `services.interval_due()`. Maßgeblich ist wie bei
    Teilen die Achse, die am weitesten ist; „Kette ölen alle 300 km“ hat kein Teil und
    keine Marke, die zweite Zeile nennt deshalb nur die Herleitung.
    """
    km, passed = due.get("km"), due.get("days")
    limit_km = getattr(interval, "interval_km", None)
    limit_days = getattr(interval, "interval_days", None)
    ratio_km = km / limit_km if limit_km and km is not None else None
    ratio_days = passed / limit_days if limit_days and passed is not None else None

    if ratio_km is not None and (ratio_days is None or ratio_km >= ratio_days):
        remaining = _distance_to_limit(km, limit_km, "km")
        detail = _used_of_limit(km, limit_km, "km") + " " + _("seit dem letzten Mal")
        ratio = ratio_km
    elif ratio_days is not None:
        remaining = _distance_to_limit(passed, limit_days, "days")
        detail = (
            _used_of_limit(passed, limit_days, "days") + " " + _("seit dem letzten Mal")
        )
        ratio = ratio_days
    else:
        remaining, detail, ratio = "", "", None

    return WearLine(
        name=(getattr(interval, "display_label", "") or "").strip(),
        part="",
        status=due.get("status", "unknown"),
        remaining=remaining,
        detail=detail,
        ratio=ratio,
    )


def line_for(item: dict) -> WearLine:
    """Ein Eintrag aus den Services, Teil oder Intervall, als Zeile."""
    if "interval" in item:
        return interval_line(item["interval"], item["due"])
    return wear_line(item["slot"].display_name, item["component"], item["wear"])


@dataclass
class BikeGroup:
    bike: Any
    lines: list[WearLine] = field(default_factory=list)
    predicted_day: str = ""
    # "~55 km", leer ohne Schätzung.
    predicted_distance: str = ""
    weather: "WeatherNote | None" = None


@dataclass(frozen=True)
class WeatherNote:
    """Der kurze Wetterbericht für den Fahrtag, fertig formuliert (siehe `weather_note`)."""

    headline: str
    facts: list[str]
    wear: str
    # Färbt den Verschleiß-Satz: "warn" mit Wetteraufschlag, sonst "ok".
    tone: str


def weather_note(report: dict | None) -> WeatherNote | None:
    """
    `ride_day_weather()["report"]` als Mailzeile. Gleiche Wortwahl wie das Dashboard
    (`next-ride/weather.ts` im Frontend) — Änderungen dort nachziehen.
    """
    if not report:
        return None
    low, high = temperature(report["temp_min"]), temperature(report["temp_max"])
    span = high
    if low != high:
        span = _("{low} bis {high}").format(low=low.split(" ")[0], high=high)
    span = span.replace("-", "−")
    headline = f"{report['condition']}, {span}" if report.get("condition") else span

    facts = []
    probability = report.get("precipitation_probability")
    rain_mm = report.get("precipitation_mm") or 0
    if probability is not None:
        risk = _("{pct} % Regenrisiko").format(pct=probability)
        if rain_mm >= 0.5:
            risk += f", {rain(rain_mm)}"
        facts.append(risk)
    wind = speed(report["wind_kmh"])
    if report.get("wind_from"):
        wind = _("Wind aus {direction}, {speed}").format(
            direction=report["wind_from"], speed=wind
        )
    else:
        wind = _("Wind {speed}").format(speed=wind)
    if report.get("gusts_kmh"):
        # Ohne Einheit, die steht schon beim Wind davor.
        gusts = speed(report["gusts_kmh"]).split(" ")[0]
        wind += ", " + _("Böen {speed}").format(speed=gusts)
    facts.append(wind)

    wear = report.get("wear") or {}
    return WeatherNote(
        headline=headline,
        facts=facts,
        wear=wear.get("text", ""),
        tone="warn" if wear.get("driver") else "ok",
    )


def _sorted(lines: list[WearLine]) -> list[WearLine]:
    return sorted(
        lines, key=lambda line: (_STATUS_ORDER.get(line.status, 9), -(line.ratio or 0))
    )


def group_warnings(warnings: Iterable[dict]) -> list[BikeGroup]:
    """Die Einträge aus `get_new_component_warnings()` je Rad (Teile und Pflege-Intervalle), das Dringendste zuerst."""
    groups: dict[int, BikeGroup] = {}
    for item in warnings:
        bike = item["bike"]
        group = groups.setdefault(bike.id, BikeGroup(bike=bike))
        group.lines.append(line_for(item))
    for group in groups.values():
        group.lines = _sorted(group.lines)
    return list(groups.values())


def group_predictions(predictions: Iterable[dict]) -> list[BikeGroup]:
    """Die Einträge aus `get_predicted_unsafe_bikes()`, Zahlen auf den Fahrttag projiziert."""
    return [
        BikeGroup(
            bike=p["bike"],
            predicted_day=weekday_and_date(p["predicted_date"]),
            predicted_distance=(
                f"~{distance(p['predicted_km'])}" if p.get("predicted_km") else ""
            ),
            weather=weather_note(p.get("weather")),
            lines=_sorted([line_for(c) for c in p["components"]]),
        )
        for p in predictions
    ]


def warning_headline(groups: list[BikeGroup]) -> str:
    """'2 Teile überfällig, 1 bald fällig' — der Befund als Überschrift."""
    lines = [line for group in groups for line in group.lines]
    critical = sum(line.status == "critical" for line in lines)
    warn = sum(line.status == "warn" for line in lines)
    overdue = ngettext("{n} Teil überfällig", "{n} Teile überfällig", critical)
    if critical and warn:
        # „2 Teile überfällig, 1 bald fällig“: beim zweiten ist klar, was gezählt wird.
        soon = ngettext("{n} bald fällig", "{n} bald fällig", warn)
        return f"{overdue.format(n=critical)}, {soon.format(n=warn)}"
    if critical:
        return overdue.format(n=critical)
    return ngettext("{n} Teil bald fällig", "{n} Teile bald fällig", warn).format(
        n=warn
    )


def warning_subject(groups: list[BikeGroup]) -> str:
    """Der Betreff nennt das dringendste Teil, damit man ihn ohne Öffnen versteht."""
    lines = _sorted([line for group in groups for line in group.lines])
    first = lines[0]
    if len(lines) == 1:
        return f"{first.name}: {first.remaining}" if first.remaining else first.name
    others = len(lines) - 1
    return ngettext(
        "{name} und {n} weiteres Teil fällig",
        "{name} und {n} weitere Teile fällig",
        others,
    ).format(name=first.name, n=others)


def prediction_subject(groups: list[BikeGroup]) -> str:
    lines = [line for group in groups for line in group.lines]
    if len(lines) == 1:
        return _("Vor der nächsten Fahrt: {name} prüfen").format(name=lines[0].name)
    return ngettext(
        "Vor der nächsten Fahrt: {n} Teil prüfen",
        "Vor der nächsten Fahrt: {n} Teile prüfen",
        len(lines),
    ).format(n=len(lines))
