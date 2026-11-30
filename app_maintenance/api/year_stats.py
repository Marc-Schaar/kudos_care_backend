"""
Die Jahresbilanz eines Rads für den Showroom: wie viel es gefahren wurde, wie oft nass,
und was das Wetter dabei an Verschleiß gekostet hat.

Rechnet mit **derselben** Formel wie `WeatherWearService` (`WeatherWearCalculator`) und
derselben Regel für „nass" wie das Frontend (`WET_MM_PER_HOUR` in
`app-activity/models/ride-insights.ts`, dort nachziehen). Persistiert wird nichts: die
Bilanz ist eine Summe über die Fahrten eines Jahres, drei Queries unabhängig von deren
Anzahl.
"""

from datetime import UTC, datetime

from app_dashboard.api.ride_rain import ride_precipitation
from app_maintenance.models import (
    Bike,
    ComponentCategory,
    ComponentSlot,
    ComponentStatus,
    WeatherSensitivityCoefficient,
)

from .services import WeatherWearCalculator

#: Ab hier zählt eine Fahrt als nass (mm/h während der Fahrt). Kopie des Frontend-Werts.
WET_MM_PER_HOUR = 0.2

DRIVERS = ("rain", "cold", "heat", "wind")


def _year_bounds(year: int) -> tuple[datetime, datetime]:
    # `Ride.start_date` ist Stravas Ortszeit mit "Z" (siehe CLAUDE.md, app_dashboard) —
    # die Jahresgrenze also ebenfalls als "UTC" lesen, sonst rutscht die Silvesterfahrt
    # ins falsche Jahr.
    return datetime(year, 1, 1, tzinfo=UTC), datetime(year + 1, 1, 1, tzinfo=UTC)


def bike_year_stats(bike: Bike, year: int) -> dict:
    """
    `weather_wear` gilt je `ComponentCategory` der Teile, die **heute** am Rad sind —
    gefragt ist „was hat das Wetter dieses Jahr an meinem Antrieb verschlissen", nicht
    die Historie einzelner Teile (die steht in `ride_wear_breakdown`). Wie dort ist der
    Aufschlag je Kategorie, nicht je Teil summiert: jedes Teil einer Kategorie zahlt
    denselben Multiplikator.

    Die Aufteilung auf die Treiber (Regen/Kälte/...) verteilt den tatsächlichen,
    gekappten Aufschlag im Verhältnis der ungekappten Beiträge — so ergibt die Summe der
    Treiber genau `extra_km`.
    """
    from app_dashboard.models import Ride

    start, end = _year_bounds(year)
    rides = Ride.objects.filter(
        bike=bike,
        start_date__gte=start,
        start_date__lt=end,
        distance__isnull=False,
    ).only("distance", "weather_data", "start_date", "elapsed_time")

    categories = set(
        ComponentSlot.objects.on_bike(bike)
        .filter(components__status=ComponentStatus.MOUNTED)
        .values_list("template__category", flat=True)
    )
    coefficients = list(
        WeatherSensitivityCoefficient.objects.filter(category__in=categories)
    )

    distance_km = 0.0
    ride_count = 0
    wet_ride_count = 0
    extra: dict[str, dict[str, float]] = {
        coeff.category: dict.fromkeys(DRIVERS, 0.0) for coeff in coefficients
    }

    for ride in rides:
        km = ride.distance / 1000
        distance_km += km
        ride_count += 1
        if not ride.weather_data:
            continue

        precip = ride_precipitation(
            ride.weather_data, ride.start_date, ride.elapsed_time
        )
        if precip is not None and precip >= WET_MM_PER_HOUR:
            wet_ride_count += 1

        for coeff in coefficients:
            detail = WeatherWearCalculator.ride_multiplier_detail(
                ride.weather_data, coeff, ride.start_date, ride.elapsed_time
            )
            ride_extra = km * (detail["multiplier"] - 1.0)
            raw = sum(detail["contributions"].values())
            if ride_extra <= 0 or raw <= 0:
                continue
            for driver in DRIVERS:
                share = detail["contributions"][driver] / raw
                extra[coeff.category][driver] += ride_extra * share

    weather_wear = []
    for category, drivers in extra.items():
        total = sum(drivers.values())
        if round(total) <= 0:
            continue
        weather_wear.append(
            {
                "category": category,
                "category_display": ComponentCategory(category).label,
                "extra_km": round(total),
                "drivers": {key: round(value) for key, value in drivers.items()},
            }
        )
    weather_wear.sort(key=lambda entry: entry["extra_km"], reverse=True)

    return {
        "year": year,
        "distance_km": round(distance_km),
        "ride_count": ride_count,
        "wet_ride_count": wet_ride_count,
        "weather_wear": weather_wear,
    }
