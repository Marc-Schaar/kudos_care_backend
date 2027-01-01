"""
Steht in der Datei, dass es eine Radfahrt war?

Wer sein ganzes Archiv mitbringt, hat auch Läufe, Wanderungen und Schwimmen darin. Die
Dateien sagen es selbst: FIT in der Sitzung, TCX am `Sport`, GPX im `<type>`. Ausgeschlossen
wird nur, was sich als etwas anderes ausweist; „Sonstiges“ und keine Angabe heißen „weiß
nicht“. Die App liest dieselben Angaben schon vor dem Hochladen
(`app-activity/models/ride-scan.ts` im Frontend): ändert sich hier etwas, dort nachziehen.
"""

import re

CYCLING = "cycling"
OTHER = "other"
UNKNOWN = ""

#: Sagt nichts: FIT „generic“, TCX „Other“, GPX ohne oder mit Platzhalter.
_SAYS_NOTHING = {"", "generic", "other", "default", "unknown", "all", "0"}
#: Stravas GPX-Dateien nannten die Sportart lange als Zahl. 1 ist Radfahren.
_STRAVA_RIDE = "1"

_MOTOR = re.compile(r"motor(_|\s)?(cycl|bik)")
_BY_BIKE = re.compile(
    r"cycl|bik|v[eé]lo|cicl|bici|radfahr|radsport|rennrad|mtb|gravel"
    r"|(^|[^a-z])e?ride($|[^a-z])"
)
_INDOOR = re.compile(r"indoor|virtual|spin|trainer")


def _normal(sport) -> str:
    return str(sport if sport is not None else "").strip().lower()


def kind_of(sport) -> str:
    value = _normal(sport)
    if value in _SAYS_NOTHING:
        return UNKNOWN
    if value == _STRAVA_RIDE:
        return CYCLING
    if _MOTOR.search(value):
        return OTHER
    return CYCLING if _BY_BIKE.search(value) else OTHER


def sounds_indoor(*values) -> bool:
    """Auf der Rolle oder virtuell. Dann gilt der Ort in der Datei nicht."""
    return any(_INDOOR.search(_normal(value)) for value in values)
