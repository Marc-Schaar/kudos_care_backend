"""
Straßennässe für den Verschleiß (`api/road_wetness.py`): Regen in Stufen, und eine Straße,
die nach dem Regen je nach Sonne, Temperatur, Luftfeuchte und Wind unterschiedlich lange
nass bleibt. Reine Formel-Tests, keine DB.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from django.test import SimpleTestCase

from .api.road_wetness import (
    LOOKBACK_HOURS,
    evaporation_mm_h,
    rain_tier,
    ride_wetness,
)
from .api.wind import get_filtered_weather

START = datetime(2026, 11, 17, 10, 0, tzinfo=timezone.utc)
TWO_HOURS = 2 * 3600


def _label(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M")


def _weather(rain_by_hour_end: dict[int, float], **drivers) -> dict:
    """
    `weather_data` in der gespeicherten Form: `before` mit den Stunden vor dem Start,
    darunter das Fahrtfenster. Schlüssel von `rain_by_hour_end` = Stunde (Ortszeit), deren
    Ende gemeint ist, wie bei Open-Meteo.
    """
    temp = drivers.get("temp", 8.0)
    wind = drivers.get("wind", 5.0)
    sun = drivers.get("sun", 0.0)
    humidity = drivers.get("humidity", 90.0)

    def block(hours: list[datetime]) -> dict:
        return {
            "time": [_label(h) for h in hours],
            "precipitation": [rain_by_hour_end.get(h.hour, 0.0) for h in hours],
            "temperature_2m": [temp for _ in hours],
            "wind_speed_10m": [wind for _ in hours],
            "shortwave_radiation": [sun for _ in hours],
            "relative_humidity_2m": [humidity for _ in hours],
        }

    before = [START - timedelta(hours=h) for h in range(LOOKBACK_HOURS - 1, 0, -1)]
    during = [START + timedelta(hours=h) for h in range(0, 3)]
    return {**block(during), "before": block(before)}


class RainTierTests(SimpleTestCase):
    def test_tiers(self):
        self.assertEqual(rain_tier(None), 0.0)
        self.assertEqual(rain_tier(0.05), 0.0)
        self.assertEqual(rain_tier(0.2), 1.0)
        self.assertEqual(rain_tier(2.0), 1.5)
        self.assertEqual(rain_tier(8.0), 2.0)


class EvaporationTests(SimpleTestCase):
    def test_summer_sun_dries_a_wet_road_within_the_hour(self):
        self.assertGreater(evaporation_mm_h(25.0, 15.0, 700.0, 50.0), 0.5)

    def test_grey_november_morning_keeps_it_wet_for_hours(self):
        self.assertLess(evaporation_mm_h(5.0, 5.0, 20.0, 90.0), 0.1)

    def test_each_driver_speeds_up_drying(self):
        base = evaporation_mm_h(12.0, 5.0, 100.0, 70.0)
        self.assertGreater(evaporation_mm_h(12.0, 30.0, 100.0, 70.0), base)  # Wind
        self.assertGreater(evaporation_mm_h(12.0, 5.0, 500.0, 70.0), base)  # Sonne
        self.assertGreater(evaporation_mm_h(24.0, 5.0, 100.0, 70.0), base)  # Wärme
        self.assertGreater(
            evaporation_mm_h(12.0, 5.0, 100.0, 40.0), base
        )  # trockene Luft

    def test_missing_values_assume_slow_drying(self):
        self.assertLessEqual(
            evaporation_mm_h(12.0, None, None, None),
            evaporation_mm_h(12.0, 5.0, 100.0, 70.0),
        )


class RideWetnessTests(SimpleTestCase):
    def test_dry_day_is_zero(self):
        wetness = ride_wetness(_weather({}), START, TWO_HOURS)
        self.assertEqual(wetness["rain_factor"], 0.0)
        self.assertEqual(wetness["wet_share"], 0.0)

    def test_no_rain_values_is_unknown(self):
        self.assertIsNone(ride_wetness({"time": ["2026-11-17T10:00"]}, START, 3600))

    def test_shower_before_the_start_still_counts_on_a_grey_day(self):
        # Guss von 8 bis 9 Uhr, losgefahren um 10: im November ist die Straße noch nass.
        wetness = ride_wetness(_weather({9: 3.0}), START, TWO_HOURS)
        self.assertGreater(wetness["road_water_at_start_mm"], 0.3)
        self.assertEqual(wetness["wet_share"], 1.0)
        self.assertGreater(wetness["rain_factor"], 0.4)

    def test_sun_and_wind_dry_the_road_before_the_start(self):
        grey = ride_wetness(_weather({9: 3.0}), START, TWO_HOURS)
        sunny = ride_wetness(
            _weather({9: 3.0}, temp=24.0, wind=20.0, sun=700.0, humidity=50.0),
            START,
            TWO_HOURS,
        )
        self.assertLess(sunny["rain_factor"], grey["rain_factor"] / 2)

    def test_wind_alone_shortens_the_wet_part(self):
        calm = ride_wetness(
            _weather({9: 1.0}, wind=0.0, humidity=60.0), START, TWO_HOURS
        )
        windy = ride_wetness(
            _weather({9: 1.0}, wind=40.0, humidity=60.0), START, TWO_HOURS
        )
        self.assertLess(windy["rain_factor"], calm["rain_factor"])

    def test_long_ago_rain_has_dried(self):
        # 22-23 Uhr am Vorabend, warm und sonnig tagsüber: am Morgen trocken.
        weather = _weather({23: 2.0}, temp=20.0, sun=400.0, humidity=50.0, wind=15.0)
        self.assertEqual(ride_wetness(weather, START, TWO_HOURS)["rain_factor"], 0.0)

    def test_short_shower_counts_for_its_duration_plus_the_wet_road(self):
        weather = _weather({})
        quarters = [START + timedelta(minutes=15 * (i + 1)) for i in range(8)]
        weather["ride_rain"] = {
            "time": [_label(q) for q in quarters],
            # Nur die erste Viertelstunde regnet es (4 mm/h).
            "precipitation": [4.0] + [0.0] * 7,
        }
        wetness = ride_wetness(weather, START, TWO_HOURS)
        # Regen 1/8 der Fahrt, danach bleibt die Straße an einem grauen Tag nass.
        self.assertGreater(wetness["wet_share"], 0.9)
        self.assertLess(wetness["rain_factor"], 1.0)
        self.assertGreater(wetness["rain_factor"], 2.0 / 8)

    def test_drizzle_whole_ride_counts_as_rain(self):
        weather = _weather({10: 0.2, 11: 0.2, 12: 0.2})
        self.assertAlmostEqual(
            ride_wetness(weather, START, TWO_HOURS)["rain_factor"], 1.0
        )

    def test_without_ride_times_each_hour_counts(self):
        # Vorhersage-Form: nur Listen, keine Zeiten.
        forecast = {
            "precipitation": [0.0, 2.0, 0.0, 0.0],
            "temperature_2m": [10.0] * 4,
            "wind_speed_10m": [5.0] * 4,
        }
        wetness = ride_wetness(forecast)
        self.assertGreater(wetness["wet_share"], 0.25)
        self.assertGreater(wetness["rain_factor"], 1.5 / 4)


class StoredBeforeBlockTests(SimpleTestCase):
    def test_filtered_weather_keeps_the_hours_before_the_ride(self):
        hours = [START - timedelta(hours=20) + timedelta(hours=h) for h in range(26)]
        hourly = {
            "time": [_label(h) for h in hours],
            "temperature_2m": [8.0] * len(hours),
            "precipitation": [0.5] * len(hours),
            "wind_speed_10m": [5.0] * len(hours),
            "wind_direction_10m": [270.0] * len(hours),
            "shortwave_radiation": [50.0] * len(hours),
            "relative_humidity_2m": [80.0] * len(hours),
        }
        ride = SimpleNamespace(start_date=START, elapsed_time=TWO_HOURS)
        stored = get_filtered_weather(ride, {"hourly": hourly}, [])

        self.assertEqual(len(stored["before"]["time"]), LOOKBACK_HOURS - 1)
        self.assertEqual(
            stored["before"]["time"][-1], _label(START - timedelta(hours=1))
        )
        # Fahrtfenster wie bisher: Startstunde bis eine Stunde nach dem Ende.
        self.assertEqual(stored["shortwave_radiation"], [50.0] * 4)
        self.assertNotIn("latitude", stored["before"])
