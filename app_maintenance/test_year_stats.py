"""
Die Jahresbilanz im Showroom (`GET maintenance/bikes/<id>/stats/`, `api/year_stats.py`).

Kernaussage: der Wetteraufschlag ist dieselbe Rechnung wie beim Wetter-Verschleiß der
Teile, nur über ein Kalenderjahr summiert und je Kategorie statt je Teil.
"""

from datetime import date, datetime
from datetime import timezone as dt_timezone

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from app_auth.models import StravaProfile
from app_dashboard.models import Ride
from app_maintenance.api.year_stats import bike_year_stats
from app_maintenance.models import (
    Bike,
    BikeType,
    Component,
    ComponentCategory,
    ComponentSlot,
    ComponentStatus,
    ComponentTemplate,
    WeatherSensitivityCoefficient,
)

DRY = {
    "precipitation": [0.0, 0.0],
    "temperature_2m": [18.0, 19.0],
    "wind_speed_10m": [8.0, 9.0],
}
# 6,5 mm/h ist starker Regen: Stufe 2,0 × 1,5 (Bremsen, siehe setUp) = 3,0 → roh 4,0,
# gekappt auf 3,0. Eine 20-km-Fahrt kostet also genau 40 km zusätzlich.
RAINY = {
    "precipitation": [6.0, 7.0],
    "temperature_2m": [12.0, 13.0],
    "wind_speed_10m": [10.0, 11.0],
}


def _at(year: int, month: int, day: int, hour: int = 10, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=dt_timezone.utc)


class BikeYearStatsTests(APITestCase):
    def setUp(self) -> None:
        self.user = get_user_model().objects.create_user(
            username="stats", password="pw"
        )
        self.profile = StravaProfile.objects.create(
            user=self.user,
            strava_athlete_id=83001,
            access_token="t",
            refresh_token="r",
            expires_at=0,
        )
        self.bike = Bike.objects.create(
            athlete=self.profile,
            strava_bike_id="s1",
            name="Gravel",
            bike_type=BikeType.GRAVEL,
        )
        self.client.force_login(self.user)
        session = self.client.session
        session["strava_athlete_id"] = self.profile.strava_athlete_id
        session.save()

        for category, rain in (
            (ComponentCategory.BRAKES, 1.5),
            (ComponentCategory.DRIVETRAIN, 0.5),
        ):
            WeatherSensitivityCoefficient.objects.update_or_create(
                category=category,
                defaults={
                    "rain_sensitivity": rain,
                    "heat_sensitivity": 0.0,
                    "cold_sensitivity": 0.0,
                    "wind_sensitivity": 0.0,
                },
            )
        pads = ComponentTemplate.objects.create(
            name="Bremsbelag vorne", category=ComponentCategory.BRAKES, warn_km=1000
        )
        Component.objects.create(
            slot=ComponentSlot.objects.create(bike=self.bike, template=pads),
            installed_at=date(2024, 1, 1),
            status=ComponentStatus.MOUNTED,
        )
        self._next_id = 1

    def _ride(self, start: datetime, weather=DRY, distance_m: int = 20_000) -> Ride:
        self._next_id += 1
        return Ride.objects.create(
            strava_id=self._next_id,
            name=f"Ride {self._next_id}",
            distance=distance_m,
            start_date=start,
            elapsed_time=3600,
            athlete=self.profile,
            bike=self.bike,
            weather_data=weather,
        )

    def test_counts_only_rides_of_the_year(self):
        self._ride(_at(2025, 3, 1), DRY)
        self._ride(_at(2025, 4, 1), RAINY)
        self._ride(_at(2024, 6, 1), RAINY)

        stats = bike_year_stats(self.bike, 2025)

        self.assertEqual(stats["year"], 2025)
        self.assertEqual(stats["distance_km"], 40)
        self.assertEqual(stats["ride_count"], 2)
        self.assertEqual(stats["wet_ride_count"], 1)

    def test_rain_extra_matches_the_capped_multiplier(self):
        self._ride(_at(2025, 4, 1), RAINY)

        brakes = bike_year_stats(self.bike, 2025)["weather_wear"][0]

        self.assertEqual(brakes["category"], ComponentCategory.BRAKES)
        self.assertEqual(brakes["category_display"], "Bremsen")
        self.assertEqual(brakes["extra_km"], 40)
        self.assertEqual(
            brakes["drivers"], {"rain": 40, "cold": 0, "heat": 0, "wind": 0}
        )

    def test_dry_year_has_no_weather_wear(self):
        self._ride(_at(2025, 3, 1), DRY)
        self.assertEqual(bike_year_stats(self.bike, 2025)["weather_wear"], [])

    def test_only_categories_of_mounted_parts(self):
        chain = ComponentTemplate.objects.create(
            name="Kette", category=ComponentCategory.DRIVETRAIN, warn_km=2000
        )
        Component.objects.create(
            slot=ComponentSlot.objects.create(bike=self.bike, template=chain),
            installed_at=date(2024, 1, 1),
            status=ComponentStatus.SPARE,
        )
        self._ride(_at(2025, 4, 1), RAINY)

        categories = [
            entry["category"]
            for entry in bike_year_stats(self.bike, 2025)["weather_wear"]
        ]
        self.assertEqual(categories, [ComponentCategory.BRAKES])

    def test_new_years_eve_ride_stays_in_its_year(self):
        self._ride(_at(2025, 12, 31, 23, 30))
        self.assertEqual(bike_year_stats(self.bike, 2025)["ride_count"], 1)
        self.assertEqual(bike_year_stats(self.bike, 2026)["ride_count"], 0)

    def test_endpoint_returns_requested_year(self):
        self._ride(_at(2025, 4, 1), RAINY)
        url = reverse("bike-year-stats", args=[self.bike.pk])

        response = self.client.get(url, {"year": 2025})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["ride_count"], 1)
        self.assertEqual(response.data["weather_wear"][0]["extra_km"], 20)

    def test_endpoint_defaults_to_this_year(self):
        url = reverse("bike-year-stats", args=[self.bike.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["year"], date.today().year)

    def test_invalid_or_future_year_is_rejected(self):
        url = reverse("bike-year-stats", args=[self.bike.pk])
        for year in ("abc", "1999", str(date.today().year + 1)):
            response = self.client.get(url, {"year": year})
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, year)

    def test_foreign_bike_is_404(self):
        other_user = get_user_model().objects.create_user(username="other")
        other = StravaProfile.objects.create(
            user=other_user,
            strava_athlete_id=83002,
            access_token="t",
            refresh_token="r",
            expires_at=0,
        )
        bike = Bike.objects.create(
            athlete=other, strava_bike_id="s2", name="Fremd", bike_type=BikeType.ROAD
        )
        response = self.client.get(reverse("bike-year-stats", args=[bike.pk]))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse("bike-year-stats", args=[self.bike.pk]))
        self.assertIn(
            response.status_code,
            (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
        )
