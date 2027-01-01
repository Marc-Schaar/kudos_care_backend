"""Wetter alter Fahrten nach der Einwilligung nachholen (`api/weather_backfill.py`)."""

from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Point
from django.utils import timezone
from rest_framework.test import APITestCase

from app_auth.models import Profile
from app_auth.testing import make_profile
from app_dashboard.api import weather_backfill
from app_dashboard.api.services import WeatherService
from app_dashboard.api.tasks import backfill_ride_weather
from app_dashboard.models import Ride
from app_maintenance.models import Bike

HISTORY = "app_dashboard.api.services.WeatherService.get_historical_weather"
RAIN = "app_dashboard.api.services.WeatherService.get_ride_rain"
START = datetime(2026, 6, 10, 10, tzinfo=dt_timezone.utc)


def _weather(*_args) -> dict:
    hours = [f"2026-06-10T{hour:02d}:00" for hour in range(24)]
    return {
        "hourly": {
            "time": hours,
            "temperature_2m": [15.0] * 24,
            "precipitation": [2.0] * 24,
            "wind_speed_10m": [10.0] * 24,
            "wind_direction_10m": [180.0] * 24,
        }
    }


class WeatherBackfillTests(APITestCase):
    def setUp(self) -> None:
        self.user = get_user_model().objects.create_user(username="bf", password="pw")
        self.profile = make_profile(user=self.user)
        self.bike = Bike.objects.create(athlete=self.profile, name="Grizl")
        self.client.force_login(self.user)
        for target in (
            patch.object(weather_backfill, "PAUSE_S", 0),
            patch(RAIN, return_value=None),
        ):
            target.start()
            self.addCleanup(target.stop)
        wear = patch("app_maintenance.api.tasks.recompute_weather_wear_for_bike.delay")
        self.recompute = wear.start()
        self.addCleanup(wear.stop)

    def _ride(self, **fields) -> Ride:
        return Ride.objects.create(
            **{
                "athlete": self.profile,
                "bike": self.bike,
                "name": "Alt",
                "distance": 20_000,
                "start_date": START,
                "elapsed_time": 3600,
                "start_latlng": Point(11.5, 48.1, srid=4326),
                **fields,
            }
        )

    def _consent(self) -> None:
        self.profile.weather_consent_at = timezone.now()
        self.profile.save(update_fields=["weather_consent_at"])

    def _patch_consent(self, value: bool):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.patch(
                "/api/strava/me/", {"weather_consent": value}, format="json"
            )

    @patch("app_dashboard.api.tasks.backfill_ride_weather.delay")
    def test_consent_starts_exactly_one_chain(self, delay) -> None:
        self._ride()
        self.assertTrue(self._patch_consent(True).data["weather_backfill_running"])
        self._patch_consent(True)
        self._patch_consent(False)
        self._patch_consent(True)
        delay.assert_called_once_with(self.profile.pk)

    @patch("app_dashboard.api.tasks.backfill_ride_weather.delay")
    def test_a_torn_chain_may_start_again(self, delay) -> None:
        self._ride()
        self.profile.weather_backfill_at = timezone.now() - timedelta(hours=2)
        self.profile.save(update_fields=["weather_backfill_at"])
        self._patch_consent(True)
        delay.assert_called_once()

    @patch("app_dashboard.api.tasks.backfill_ride_weather.delay")
    def test_nothing_missing_starts_nothing(self, delay) -> None:
        self._ride(weather_data={"time": []})
        self._ride(indoor="direct")
        self._ride(start_latlng=None)
        self._patch_consent(True)
        delay.assert_not_called()

    @patch(HISTORY, side_effect=_weather)
    def test_fills_old_rides_and_recomputes_wear_once(self, history) -> None:
        self._consent()
        rides = [self._ride(), self._ride(weather_data={"avg_headwind": None})]
        self.assertEqual(backfill_ride_weather(self.profile.pk), "fertig")
        for ride in rides:
            ride.refresh_from_db()
            self.assertEqual(ride.weather_data["precipitation"][0], 2.0)
        self.recompute.assert_called_once_with(self.bike.pk)
        self.profile.refresh_from_db()
        self.assertIsNone(self.profile.weather_backfill_at)

    @patch(HISTORY)
    def test_without_consent_nothing_leaves_the_server(self, history) -> None:
        self._ride()
        self.assertEqual(backfill_ride_weather(self.profile.pk), "widerrufen")
        history.assert_not_called()

    def test_withdrawal_midway_stops_before_the_next_request(self) -> None:
        self._consent()
        for _ in range(3):
            self._ride()

        def withdraw(*_args) -> dict:
            Profile.objects.filter(pk=self.profile.pk).update(weather_consent_at=None)
            return _weather()

        with patch(HISTORY, side_effect=withdraw) as history:
            backfill_ride_weather(self.profile.pk)
        self.assertEqual(history.call_count, 1)

    @patch(HISTORY, side_effect=_weather)
    def test_batches_hand_over_until_all_are_done(self, history) -> None:
        self._consent()
        for _ in range(5):
            self._ride()
        with (
            patch.object(weather_backfill, "BATCH_SIZE", 2),
            patch(
                "app_dashboard.api.tasks.backfill_ride_weather.delay",
                side_effect=backfill_ride_weather,
            ),
        ):
            backfill_ride_weather(self.profile.pk)
        self.assertEqual(history.call_count, 5)
        self.recompute.assert_called_once()

    @patch(HISTORY, return_value=None)
    def test_outage_pauses_and_gives_up_in_the_end(self, history) -> None:
        self._consent()
        for _ in range(5):
            self._ride()
        with patch(
            "app_dashboard.api.tasks.backfill_ride_weather.apply_async"
        ) as later:
            self.assertEqual(backfill_ride_weather(self.profile.pk), "später erneut")
            self.assertEqual(history.call_count, 3)
            self.assertEqual(later.call_args.args[0], (self.profile.pk, None, 1))
            self.recompute.assert_not_called()

            last = weather_backfill.MAX_ATTEMPTS
            self.assertEqual(
                backfill_ride_weather(self.profile.pk, None, last), "fertig"
            )
            later.assert_called_once()

    def test_failed_request_logs_no_coordinates(self) -> None:
        error = requests.exceptions.ConnectionError("latitude=48.1234")
        with (
            patch("app_dashboard.api.services.requests.get", side_effect=error),
            self.assertLogs("app_dashboard.api.services", level="ERROR") as logs,
        ):
            WeatherService.get_historical_weather(48.1234, 11.5, "2026-06-10")
        self.assertNotIn("48.1234", "".join(logs.output))
