"""
Was der Nutzer bei einer Prüfung misst, übersetzt in „so viel % sind verbraucht".

Ein frei geschätztes Prozent meint jeder anders. Kettenlehre und Restbelag sind dagegen
vergleichbar, für alles andere gibt es im Client beschriebene Stufen (`ESTIMATE`).
Die Grenzwerte sind übliche Werkstattwerte, keine Herstellerangabe zum einzelnen Teil.
"""

from django.db import models

# Längung in %, ab der eine Kette gewechselt gehört.
CHAIN_LIMIT = 0.75
# Anzeigen der Kettenlehre; 0 = „unter 0,5".
CHAIN_READINGS = (0.0, 0.5, 0.75, 1.0)
# Belagmaterial ohne Trägerplatte.
PAD_NEW_MM = 2.0
PAD_LIMIT_MM = 0.5


class MeasureKind(models.TextChoices):
    ESTIMATE = "estimate", "Zustand in Stufen"
    CHAIN_WEAR = "chain_wear", "Kettenlehre (%)"
    PAD_MM = "pad_mm", "Restbelag (mm)"


def consumed_pct(kind: str, value: float | None, condition: int | None) -> float | None:
    """
    Verbrauchter Anteil in % (über 100 möglich), nur wenn die Prüfung das wirklich
    hergibt. `None` für „Kettenlehre unter 0,5" (das reicht von neu bis zwei Drittel)
    und für frei geschätzte Prozente aus der Zeit vor den Messwerten.
    """
    if kind == MeasureKind.CHAIN_WEAR:
        return value / CHAIN_LIMIT * 100 if value else None
    if kind == MeasureKind.PAD_MM and value is not None:
        used = (PAD_NEW_MM - value) / (PAD_NEW_MM - PAD_LIMIT_MM) * 100
        return min(max(used, 0.0), 100.0)
    if kind == MeasureKind.ESTIMATE and condition is not None:
        return 100.0 - condition
    return None


def condition_from_measure(
    kind: str,
    value: float | None,
    shown_wear_pct: float | None,
    history_unknown: bool = False,
) -> int | None:
    """
    Restzustand in % aus dem Messwert. „Unter 0,5" sagt nur: mindestens ein Drittel ist
    übrig — innerhalb davon gilt der gerechnete Stand der App. Ist die Vorgeschichte
    unbekannt (`Component.km_gap_at`), bleibt es bei diesem Drittel.
    """
    if kind == MeasureKind.CHAIN_WEAR and value == 0:
        at_least = 100 - 0.5 / CHAIN_LIMIT * 100
        if history_unknown:
            return round(at_least)
        if shown_wear_pct is None:
            return None
        return round(min(max(100 - shown_wear_pct, at_least), 100))
    used = consumed_pct(kind, value, None)
    return None if used is None else round(min(max(100 - used, 0), 100))
