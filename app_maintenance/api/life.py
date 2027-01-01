"""
Wie lange ein Teil bei **diesem** Fahrer hält — geschätzt aus dessen eigenen Prüfungen.

Zwischen zwei Fahrern liegt mehr als zwischen Regen und Sonne: Gewicht, Gelände, Pflege.
Deshalb kommt vor der Kalibrierung der Wettergewichte (api/calibration.py) die eigene
Lebensdauer. Es zählen alle Teile derselben Vorlage, also auch die Kette davor.

Geschätzt wird ein Faktor auf die Katalog-Lebensdauer. Er startet bei 1 und bewegt sich
nur so weit, wie die Prüfungen es hergeben.
"""

from app_maintenance.measurement import MeasureKind
from app_maintenance.models import Component, ComponentCheck

# Wie stark Lebensdauern um den Katalogwert streuen; Startwert, keine Messung.
LIFE_SPREAD = 0.35
# Messfehler in Prozentpunkten Verschleiß.
MEASURE_ERROR = {
    MeasureKind.CHAIN_WEAR: 10.0,
    MeasureKind.PAD_MM: 10.0,
    MeasureKind.ESTIMATE: 15.0,
}
MIN_CHECKS = 2
# Kleinere Abweichungen sind keinen Vorschlag wert.
MIN_DEVIATION = 0.15
# Vorher ist jede Ablesung fast nur Messfehler.
MIN_EXPOSURE_PCT = 10.0


def worn_share_pct(component: Component) -> float | None:
    """Der gerechnete Verschleiß seit Einbau in %, so wie ihn die App anzeigt."""
    limit = component.effective_warn_km
    if not limit or component.weather_wear_km is None or component.km_gap_at:
        return None
    return round(component.weather_wear_km / limit * 100, 1)


def life_estimate(component: Component) -> dict:
    template = component.slot.template
    current = component.effective_warn_km
    result = {"suggested_warn_km": None, "current_warn_km": current, "check_count": 0}
    if not template.warn_km or not current:
        return result

    checks = ComponentCheck.objects.filter(
        component__slot__template=template,
        component__slot__bike__athlete_id=component.slot.bike.athlete_id,
        component__km_gap_at__isnull=True,
        checked_at_weather_wear_km__isnull=False,
    ).exclude(measure_kind="")

    precision = 1 / LIFE_SPREAD**2
    weighted = precision
    for check in checks:
        used = check.consumed_pct
        expected = check.checked_at_weather_wear_km / template.warn_km * 100
        if used is None or expected < MIN_EXPOSURE_PCT:
            continue
        error = MEASURE_ERROR[check.measure_kind]
        precision += (expected / error) ** 2
        weighted += expected * used / error**2
        result["check_count"] += 1

    if result["check_count"] < MIN_CHECKS:
        return result
    # Untergrenze, damit „wie neu" nach vielen km keine unendliche Lebensdauer ergibt.
    speed = max(weighted / precision, 0.33)
    suggested = float(round(template.warn_km / speed, -2))
    if suggested and abs(suggested / current - 1) >= MIN_DEVIATION:
        result["suggested_warn_km"] = suggested
    return result
