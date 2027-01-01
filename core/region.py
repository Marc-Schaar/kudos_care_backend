"""
Sprache und Einheiten des Lesers.

Die Sprache macht Django (`gettext`, `LocaleMiddleware`), die Quellsprache der Texte ist
Deutsch. Hier kommt dazu, was Django nicht kennt: Meilen, Fuß, °F und Zoll, und Zahlen und
Datumsangaben in der Schreibweise, die dazu passt. Gerechnet und gespeichert wird immer
metrisch, umgerechnet erst im fertigen Satz. Dieselben Einheiten wie im Frontend
(`shared/units/units.ts`).

Anfragen bringen ihre Sprache im Header mit (`Accept-Language`). Was ohne Anfrage
entsteht (Mails aus Celery), steht in `with reader(profile):`.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from typing import TYPE_CHECKING

from django.conf import settings
from django.db.models import TextChoices
from django.utils import formats, translation
from django.utils.translation import ngettext

if TYPE_CHECKING:
    from app_auth.models import Profile

KM_PER_MILE = 1.609344
MM_PER_INCH = 25.4
KG_PER_POUND = 0.45359237
M_PER_FOOT = 0.3048

NBSP = "\u00a0"


class Units(TextChoices):
    METRIC = "metric", "Kilometer, °C"
    UK = "uk", "Meilen, Fuß, °C"
    US = "us", "Meilen, Fuß, °F, Zoll"


_units: ContextVar[str] = ContextVar("units", default=Units.METRIC)


def current_units() -> str:
    return _units.get()


def current_language() -> str:
    """`de`, `en` oder `it`, nie mit Region: `en-gb` ist hier `en`."""
    language = (translation.get_language() or settings.LANGUAGE_CODE)[:2]
    known = {code for code, _ in settings.LANGUAGES}
    return language if language in known else settings.LANGUAGE_CODE


@contextmanager
def measured_in(units: str) -> Iterator[None]:
    token = _units.set(units or Units.METRIC)
    try:
        yield
    finally:
        _units.reset(token)


@contextmanager
def reader(profile: Profile) -> Iterator[None]:
    """Alles darin liest `profile`: in seiner Sprache und seinen Einheiten."""
    with translation.override(profile.language), measured_in(profile.units):
        yield


# --- Zahlen und Maße --------------------------------------------------------------------


def number(value: float, digits: int = 0) -> str:
    """1063.4 -> `1.063` (de, it) oder `1,063` (en)."""
    return formats.number_format(
        round(value, digits), digits, use_l10n=True, force_grouping=True
    )


def _imperial() -> bool:
    return _units.get() != Units.METRIC


def in_distance_unit(km: float) -> float:
    return km / KM_PER_MILE if _imperial() else km


def distance_unit() -> str:
    return "mi" if _imperial() else "km"


def distance(km: float, digits: int = 0) -> str:
    return f"{number(in_distance_unit(km), digits)} {distance_unit()}"


def speed(kmh: float) -> str:
    if _imperial():
        return f"{number(kmh / KM_PER_MILE)} mph"
    return f"{number(kmh)} km/h"


def climb(meters: float) -> str:
    if _imperial():
        return f"{number(meters / M_PER_FOOT)} ft"
    return f"{number(meters)} m"


def in_temperature_unit(celsius: float) -> float:
    return celsius * 9 / 5 + 32 if _units.get() == Units.US else celsius


def temperature_unit() -> str:
    return "°F" if _units.get() == Units.US else "°C"


def temperature(celsius: float) -> str:
    return f"{number(in_temperature_unit(celsius))} {temperature_unit()}"


def rain(mm: float) -> str:
    """Regenmenge; in Zoll mit zwei Stellen, weil 3 mm sonst `0,1 in` hießen."""
    if _units.get() == Units.US:
        return f"{number(mm / MM_PER_INCH, 2)} in"
    return f"{number(mm, 1)} mm"


def days(count: int) -> str:
    return ngettext("{n} Tag", "{n} Tage", count).format(n=number(count))


# --- Datum ------------------------------------------------------------------------------


def weekday_and_date(value: date) -> str:
    """`Samstag, 21. November`, `Saturday, November 21`, `sabato 21 novembre`."""
    language = current_language()
    if language == "de":
        pattern = "l, j. F"
    elif language == "it":
        pattern = "l j F"
    else:
        pattern = "l, F j" if _units.get() == Units.US else "l, j F"
    text = formats.date_format(value, pattern)
    return text.lower() if language == "it" else text


def full_date(value: date) -> str:
    """Datum mit Jahr und ausgeschriebenem Monat: 05/01/2026 liest jedes Land anders."""
    language = current_language()
    if language == "de":
        pattern = "j. F Y"
    elif language == "it":
        pattern = "j F Y"
    else:
        pattern = "F j, Y" if _units.get() == Units.US else "j F Y"
    text = formats.date_format(value, pattern)
    return text.lower() if language == "it" else text


def _hour(hour: int) -> tuple[str, str]:
    """15 -> ("3", "PM"); nur für Uhren mit zwölf Stunden."""
    return str(hour % 12 or 12), "AM" if hour % 24 < 12 else "PM"


def clock_span(start: int, end: int) -> str:
    """
    Zeitraum in vollen Stunden, mit Präposition, weil sie im Italienischen zum Artikel
    gehört: `von 12 bis 18 Uhr`, `from 9 AM to 2 PM`, `from 12:00 to 18:00`, `dalle 12 alle 18`.
    """
    language = current_language()
    if language == "de":
        return f"von {start} bis {end} Uhr"
    if language == "it":
        return f"dalle {start} alle {end}"
    if _units.get() != Units.US:
        return f"from {start:02}:00 to {end:02}:00"
    (first, half), (last, other) = _hour(start), _hour(end)
    begin = first if half == other else f"{first}{NBSP}{half}"
    return f"from {begin} to {last}{NBSP}{other}"


# --- KI-Texte ---------------------------------------------------------------------------

_ANSWER_LANGUAGES = {
    "de": "Deutsch",
    "en": "Englisch (amerikanische Schreibweise)",
    "it": "Italienisch (den Leser duzen)",
}


def answer_language() -> str:
    """Setzt den Satz „Antworte auf …“ im Prompt fort."""
    return _ANSWER_LANGUAGES[current_language()]


def written_for() -> str:
    """
    Kennung eines gespeicherten KI-Texts: in welcher Sprache und mit welchen Einheiten er
    geschrieben ist. Wer die Sprache wechselt, soll keinen alten deutschen Text bekommen.
    """
    return f"{current_language()}-{current_units()}"
