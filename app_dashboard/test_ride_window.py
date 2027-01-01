"""Das Fahrfenster für „Heute fahren?": Auswahl, Gewohnheit, Gründe, Endpoint."""

from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import MagicMock, patch

import requests
from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Point
from django.core.cache import cache
from django.test import SimpleTestCase
from django.utils import timezone
from rest_framework.test import APITestCase

from app_auth.models import Profile
from app_dashboard.api.ride_window import (
    Habit,
    best_window,
    build_days,
    habit_from,
    outlook,
    ride_window,
)
from app_dashboard.models import Ride

#: Ein Montag.
MONDAY = date(2026, 6, 15)


def forecast(days: int = 4, start: date = MONDAY, sunrise="05:10", sunset="21:40"):
    """Antwort von Open-Meteo: windstill, trocken, 18 °C, ab dem Vortag."""
    first = start - timedelta(days=1)
    stamps = [
        datetime(first.year, first.month, first.day) + timedelta(hours=h)
        for h in range((days + 1) * 24)
    ]
    count = len(stamps)
    dates = [(first + timedelta(days=d)).isoformat() for d in range(days + 1)]
    return {
        "timezone": "Europe/Berlin",
        "hourly": {
            "time": [s.isoformat(timespec="minutes") for s in stamps],
            "temperature_2m": [18.0] * count,
            "precipitation": [0.0] * count,
            "precipitation_probability": [0] * count,
            "wind_speed_10m": [8.0] * count,
            "wind_gusts_10m": [15.0] * count,
            "wind_direction_10m": [270] * count,
            "weather_code": [1] * count,
            "shortwave_radiation": [300.0] * count,
            "relative_humidity_2m": [55] * count,
        },
        "daily": {
            "time": dates,
            "sunrise": [f"{d}T{sunrise}" for d in dates],
            "sunset": [f"{d}T{sunset}" for d in dates],
        },
    }


def put(payload, day: date, hours, **values):
    """Setzt Werte für die Stunden ab `hours`; Regen und Code gelten für die Stunde danach."""
    stamps = payload["hourly"]["time"]
    for hour in hours:
        at = datetime(day.year, day.month, day.day, hour)
        for name, value in values.items():
            shift = name in (
                "precipitation",
                "precipitation_probability",
                "weather_code",
            )
            stamp = at + timedelta(hours=1 if shift else 0)
            index = stamps.index(stamp.isoformat(timespec="minutes"))
            payload["hourly"][name][index] = value
    return payload


def today(payload):
    return next(day for day in build_days(payload) if day.day == MONDAY)


class BestWindowTests(SimpleTestCase):
    def test_a_fine_day_is_one_long_window(self):
        window = best_window(today(forecast()), Habit())
        self.assertEqual(window.level, "good")
        self.assertEqual((window.start.hour, window.end.hour), (5, 22))
        self.assertEqual(window.reasons, [])

    def test_rain_until_noon_leaves_the_afternoon(self):
        """Nach dem Regen muss erst die Straße abtrocknen."""
        payload = put(forecast(), MONDAY, range(4, 12), precipitation=1.2)
        window = best_window(today(payload), Habit())
        self.assertEqual(window.level, "good")
        self.assertGreater(window.start.hour, 12)
        self.assertEqual(window.end.hour, 22)

    def test_rain_all_day_is_poor_and_says_why(self):
        payload = put(forecast(), MONDAY, range(0, 23), precipitation=2.0)
        window = best_window(today(payload), Habit())
        self.assertEqual(window.level, "poor")
        self.assertEqual(window.reasons[0], "rain")

    def test_drizzle_or_a_wet_road_is_only_fair(self):
        payload = put(forecast(), MONDAY, range(0, 23), precipitation=0.2)
        self.assertEqual(best_window(today(payload), Habit()).level, "fair")

    def test_thunderstorm_is_never_recommended(self):
        payload = put(forecast(), MONDAY, range(0, 23), weather_code=95)
        window = best_window(today(payload), Habit())
        self.assertEqual((window.level, window.reasons), ("poor", ["thunder"]))

    def test_window_stops_before_the_storm(self):
        payload = put(forecast(), MONDAY, range(15, 20), wind_gusts_10m=90.0)
        window = best_window(today(payload), Habit())
        self.assertEqual(window.level, "good")
        self.assertLessEqual(window.end.hour, 15)

    def test_frost_on_a_wet_road_is_ice(self):
        payload = forecast()
        hourly = payload["hourly"]
        count = len(hourly["time"])
        hourly["temperature_2m"] = [-1.0] * count
        hourly["shortwave_radiation"] = [0.0] * count
        hourly["relative_humidity_2m"] = [95] * count
        put(payload, MONDAY - timedelta(days=1), range(14, 22), precipitation=1.0)
        window = best_window(today(payload), Habit())
        self.assertEqual((window.level, window.reasons), ("poor", ["ice"]))

    def test_dry_frost_is_cold_but_no_ice(self):
        payload = forecast()
        payload["hourly"]["temperature_2m"] = [-3.0] * len(payload["hourly"]["time"])
        window = best_window(today(payload), Habit())
        self.assertEqual((window.level, window.reasons), ("fair", ["cold"]))

    def test_usual_hours_come_first_even_after_dark(self):
        payload = forecast(sunrise="08:10", sunset="16:20")
        habit = Habit(ride_hours=1, weekday=(17, 18))
        window = best_window(today(payload), habit)
        self.assertTrue(window.by_habit)
        self.assertEqual(window.start.hour, 17)
        self.assertTrue(window.as_dict()["dark"])

    def test_bad_weather_at_the_usual_hour_opens_the_rest_of_the_day(self):
        payload = put(forecast(), MONDAY, range(16, 22), precipitation=3.0)
        window = best_window(today(payload), Habit(weekday=(17, 18)))
        self.assertFalse(window.by_habit)
        self.assertEqual(window.level, "good")
        self.assertLessEqual(window.end.hour, 16)

    def test_past_hours_are_gone(self):
        window = best_window(today(forecast()), Habit(), datetime(2026, 6, 15, 16))
        self.assertEqual(window.start.hour, 16)

    def test_nothing_left_in_the_evening(self):
        self.assertIsNone(
            best_window(today(forecast()), Habit(), datetime(2026, 6, 15, 23))
        )

    def test_polar_night_still_has_a_day(self):
        payload = forecast()
        payload["daily"]["sunrise"] = ["1970-01-01T00:00"] * 5
        payload["daily"]["sunset"] = ["1970-01-01T00:00"] * 5
        window = best_window(today(payload), Habit())
        self.assertEqual((window.start.hour, window.end.hour), (8, 20))


class OutlookTests(SimpleTestCase):
    def test_bad_day_names_the_next_good_one(self):
        payload = put(forecast(), MONDAY, range(0, 23), precipitation=2.0)
        put(payload, MONDAY + timedelta(days=1), range(0, 23), precipitation=2.0)
        found = outlook(build_days(payload), Habit(), datetime(2026, 6, 15, 7))
        self.assertTrue(found.is_today)
        self.assertEqual(found.better[0].day, MONDAY + timedelta(days=2))

    def test_last_good_day_before_the_rain(self):
        payload = forecast()
        for ahead in (1, 2, 3):
            hours = range(0, 23) if ahead == 3 else range(0, 24)
            day = MONDAY + timedelta(days=ahead)
            put(payload, day, hours, precipitation=2.0)
        found = outlook(build_days(payload), Habit(), datetime(2026, 6, 15, 7))
        self.assertTrue(found.last_chance)
        self.assertIsNone(found.better)

    def test_after_the_ride_it_is_about_tomorrow(self):
        days = build_days(forecast())
        found = outlook(days, Habit(), datetime(2026, 6, 15, 12), ridden_today=True)
        self.assertEqual(found.day.day, MONDAY + timedelta(days=1))

    def test_late_evening_shows_tomorrow(self):
        found = outlook(build_days(forecast()), Habit(), datetime(2026, 6, 15, 22))
        self.assertFalse(found.is_today)

    def test_hours_reach_from_daylight_to_the_habit_without_a_gap(self):
        payload = forecast(sunrise="08:10", sunset="16:20")
        habit = Habit(ride_hours=1, weekday=(18, 19))
        found = outlook(build_days(payload), habit, datetime(2026, 6, 15, 7))
        hours = [h["start"][11:13] for h in found.as_dict()["day"]["hours"]]
        self.assertEqual(hours, [f"{h:02}" for h in range(8, 20)])


class HabitTests(SimpleTestCase):
    def rides(self, hours, day=MONDAY, seconds=5400):
        return [
            (datetime(day.year, day.month, day.day, h) - timedelta(days=7 * i), seconds)
            for i, h in enumerate(hours)
        ]

    def test_commuter_after_work(self):
        habit = habit_from(self.rides([17, 17, 18, 17, 17]), MONDAY)
        self.assertEqual(habit.weekday, (17, 18))
        self.assertIsNone(habit.weekend)
        self.assertEqual(habit.ride_hours, 2)

    def test_scattered_starts_are_no_habit(self):
        habit = habit_from(self.rides([7, 12, 18, 9, 20, 15]), MONDAY)
        self.assertIsNone(habit.weekday)

    def test_few_or_old_rides_are_no_habit(self):
        self.assertEqual(habit_from(self.rides([17, 17]), MONDAY), Habit())
        old = self.rides([17] * 6, day=MONDAY - timedelta(days=200))
        self.assertIsNone(habit_from(old, MONDAY).weekday)


class RideWindowViewTests(APITestCase):
    url = "/api/ride-window/"

    def setUp(self):
        cache.clear()
        user = get_user_model().objects.create_user("window", password="pw")
        self.profile = Profile.objects.create(
            user=user, weather_consent_at=timezone.now()
        )
        self.client.force_login(user)

    def ride(self, start: datetime, **extra):
        return Ride.objects.create(
            athlete=self.profile,
            name="Runde",
            distance=30000,
            start_date=start.replace(tzinfo=dt_timezone.utc),
            start_latlng=Point(6.78912, 51.23456, srid=4326),
            **extra,
        )

    def answer(self, payload=None):
        response = MagicMock()
        response.json.return_value = payload or forecast(start=timezone.now().date())
        return patch(
            "app_dashboard.api.ride_window.requests.get", return_value=response
        )

    def test_without_consent_no_coordinates_leave(self):
        self.ride(datetime(2026, 6, 1, 17))
        Profile.objects.update(weather_consent_at=None)
        with self.answer() as get:
            res = self.client.get(self.url)
        self.assertEqual(res.data, {"status": "consent_required", "outlook": None})
        get.assert_not_called()

    def test_without_a_ride_there_is_no_place(self):
        self.assertEqual(self.client.get(self.url).data["status"], "no_location")

    def test_answers_with_a_window_and_rounds_the_place(self):
        self.ride(datetime(2026, 6, 1, 17))
        with self.answer() as get:
            res = self.client.get(self.url)
            self.client.get(self.url)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["status"], "ok")
        self.assertIn(res.data["outlook"]["day"]["level"], ("good", "fair"))
        get.assert_called_once()
        params = get.call_args.kwargs["params"]
        self.assertEqual((params["latitude"], params["longitude"]), (51.23, 6.79))

    def test_outage_is_no_error(self):
        self.ride(datetime(2026, 6, 1, 17))
        with patch(
            "app_dashboard.api.ride_window.requests.get",
            side_effect=requests.ConnectionError("lat=51.23"),
        ):
            with self.assertLogs("app_dashboard.api.ride_window", "WARNING") as logs:
                res = self.client.get(self.url)
        self.assertEqual(res.data["status"], "unavailable")
        self.assertNotIn("51.23", "".join(logs.output))

    def test_trainer_rides_say_nothing_about_place_or_time(self):
        self.ride(datetime(2026, 6, 1, 17), indoor="direct")
        self.assertEqual(self.client.get(self.url).data["status"], "no_location")

    def test_ride_today_moves_on_to_tomorrow(self):
        moment = datetime(2026, 6, 15, 10, 0, tzinfo=dt_timezone.utc)
        self.ride(datetime(2026, 6, 15, 8))
        with self.answer(forecast()):
            found = ride_window(self.profile, now=moment).outlook
        self.assertTrue(found.ridden_today)
        self.assertEqual(found.day.day, MONDAY + timedelta(days=1))

    def test_needs_a_session(self):
        self.client.logout()
        self.assertIn(self.client.get(self.url).status_code, (401, 403))
