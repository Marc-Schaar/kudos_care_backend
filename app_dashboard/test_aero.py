"""
Aero-Auswertung (`api/aero.py`) an simulierten Fahrten mit bekannter Wahrheit.

Der Simulator fährt bei konstanter Leistung und rechnet das Tempo aus derselben
Leistungsbilanz zurück, mit echtem Wind. Die Auswertung bekommt nur den Modellwind, der
absichtlich um 1 m/s daneben liegt — genau der Fehler, um den es im Plan geht.
"""

import math
import random
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.test import SimpleTestCase

from app_dashboard.api.aero import (
    CRR,
    ETA,
    WIND_HEIGHT_FACTOR,
    AeroInputs,
    G,
    air_density,
    analyse,
    validate_markers,
    window_power_balance,
)

START = datetime(2026, 6, 6, 9, 0, tzinfo=dt_timezone.utc)
MASS = 84.0
CRR_ROAD = CRR["road"]
RHO = air_density(20.0, 100.0)
TRUE_WIND_MS = 4.0  # auf Fahrerhöhe
WIND_FROM = 270.0
MODEL_ERROR_MS = 1.0  # der Modellwind sagt 3 statt 4 m/s
CDA = {"hoods": 0.32, "drops": 0.28}


def _speed_for(power, cda, headwind):
    """Tempo, bei dem Luft + Rollen genau die Leistung verbrauchen (Bisektion)."""
    lo, hi = 0.5, 25.0
    for _ in range(60):
        v = (lo + hi) / 2
        v_air = v + headwind
        need = 0.5 * RHO * cda * v_air * abs(v_air) * v + CRR_ROAD * MASS * G * v
        if need > power * ETA:
            hi = v
        else:
            lo = v
    return (lo + hi) / 2


def _move(lat, lon, heading_deg, meters):
    d = meters / 6_371_000
    h = math.radians(heading_deg)
    lat1, lon1 = math.radians(lat), math.radians(lon)
    lat2 = math.asin(
        math.sin(lat1) * math.cos(d) + math.cos(lat1) * math.sin(d) * math.cos(h)
    )
    lon2 = lon1 + math.atan2(
        math.sin(h) * math.sin(d) * math.cos(lat1),
        math.cos(d) - math.sin(lat1) * math.sin(lat2),
    )
    return math.degrees(lat2), math.degrees(lon2)


def simulate(legs, position_at, power=230.0, noise=0.0, seed=1):
    """
    `legs`: [(Kurs in Grad, Sekunden)]. `position_at(t, leg_index)` liefert die Position.
    Gibt Streams im Format von `RideStream` und die Marken zurück.
    """
    rng = random.Random(seed)
    lat, lon = 50.7, 7.1
    times, latlngs, watts, alt, markers = [], [], [], [], []
    t = 0
    last_key = None
    for leg, (heading, seconds) in enumerate(legs):
        headwind = TRUE_WIND_MS * math.cos(math.radians(WIND_FROM - heading))
        for _ in range(seconds):
            key = position_at(t, leg)
            if key != last_key:
                markers.append({"t": t, "key": key, "name": ""})
                last_key = key
            p = power * (1 + rng.gauss(0, noise)) if noise else power
            v = _speed_for(p, CDA[key], headwind)
            times.append(t)
            latlngs.append([lat, lon])
            watts.append(p)
            alt.append(100.0)
            lat, lon = _move(lat, lon, heading, v)
            t += 1
    return times, latlngs, watts, alt, markers


def _hourly():
    model_ms = TRUE_WIND_MS - MODEL_ERROR_MS
    kmh_10m = model_ms / WIND_HEIGHT_FACTOR * 3.6
    hours = [START + timedelta(hours=h) for h in range(-1, 5)]
    return {
        "time": [h.strftime("%Y-%m-%dT%H:%M") for h in hours],
        "wind_speed_10m": [kmh_10m] * len(hours),
        "wind_direction_10m": [WIND_FROM] * len(hours),
        "temperature_2m": [20.0] * len(hours),
        "precipitation": [0.0] * len(hours),
    }


def inputs(times, latlngs, watts, alt, markers, base="hoods", hourly=None):
    return AeroInputs(
        times=times,
        latlngs=latlngs,
        watts=watts,
        altitude=alt,
        hourly=_hourly() if hourly is None else hourly,
        start=START,
        mass_kg=MASS,
        mass_assumed=False,
        crr=CRR_ROAD,
        markers=validate_markers(markers),
        base_key=base,
    )


def alternate(block_s=120):
    return lambda t, leg: "hoods" if (t // block_s) % 2 == 0 else "drops"


SQUARE = [(0, 600), (90, 600), (180, 600), (270, 600)]


def _position(result, key):
    return next(p for p in result["positions"] if p["key"] == key)


class SharedExampleTests(SimpleTestCase):
    """Dasselbe Beispiel steht in `core/aero.spec.ts` — Formel und Konstanten gleich."""

    def test_window_power_balance(self):
        y, x = window_power_balance(250, 10, 1.2, 84, 0.004)
        self.assertAlmostEqual(y, 250 * 0.975 - 0.004 * 84 * 9.80665 * 10, places=6)
        self.assertAlmostEqual(x, 600.0)
        self.assertAlmostEqual(y / x, 0.3513, places=4)

    def test_air_density_at_sea_level_15_degrees(self):
        self.assertAlmostEqual(air_density(15, 0), 1.225, places=3)


class PositionComparisonTests(SimpleTestCase):
    def test_alternating_positions_recover_the_ratio_despite_wind_error(self):
        result = analyse(inputs(*simulate(SQUARE, alternate())))

        self.assertEqual(result["status"], "ok")
        drops = _position(result, "drops")["comparison"]
        self.assertEqual(drops["status"], "ok")
        expected = (CDA["drops"] / CDA["hoods"] - 1) * 100  # −12,5 %
        self.assertAlmostEqual(drops["pct"], expected, delta=1.0)
        self.assertLess(drops["watts"], 0)
        self.assertGreater(drops["time_s"], 0)

    def test_positions_only_in_opposite_directions_are_not_compared(self):
        """Bremsgriffe hin, Unterlenker zurück: kein fairer Vergleich, keine Zahl."""
        out_and_back = [(90, 900), (270, 900)]
        result = analyse(
            inputs(*simulate(out_and_back, lambda t, leg: ["hoods", "drops"][leg]))
        )

        drops = _position(result, "drops")["comparison"]
        self.assertEqual(drops["status"], "no_common_direction")

    def test_noise_widens_the_range_but_keeps_the_center(self):
        result = analyse(inputs(*simulate(SQUARE, alternate(), noise=0.05)))

        drops = _position(result, "drops")["comparison"]
        self.assertAlmostEqual(drops["pct"], -12.5, delta=3.0)
        self.assertGreater(drops["pct_range"], 0)

    def test_settling_time_after_a_change_is_dropped(self):
        result = analyse(inputs(*simulate(SQUARE, alternate(block_s=40))))
        # 40-s-Blöcke: nach 10 s Einschwingen passt kaum ein ruhiges Fenster hinein,
        # aber die Rechnung darf nicht an Fenstern über einen Wechsel hängen.
        for position in result.get("positions", []):
            comparison = position["comparison"]
            if comparison and comparison["status"] == "ok":
                self.assertAlmostEqual(comparison["pct"], -12.5, delta=1.5)


class AbsoluteCdaTests(SimpleTestCase):
    def test_wind_error_and_cda_are_estimated_with_several_directions(self):
        result = analyse(inputs(*simulate(SQUARE, alternate())))

        self.assertEqual(result["fit_status"], "ok")
        self.assertAlmostEqual(result["cda"], CDA["hoods"], delta=0.01)
        self.assertAlmostEqual(
            _position(result, "drops")["cda"], CDA["drops"], delta=0.01
        )
        self.assertAlmostEqual(
            result["wind_error"]["speed_ms"], MODEL_ERROR_MS, delta=0.3
        )
        self.assertLess(
            abs((result["wind_error"]["from_deg"] - WIND_FROM + 180) % 360 - 180), 20
        )
        self.assertGreater(result["share"]["air"], 50)
        self.assertGreater(result["at_speed"]["air_pct"], 50)

    def test_one_direction_gives_no_absolute_value(self):
        straight = [(45, 1800)]
        result = analyse(inputs(*simulate(straight, alternate())))

        self.assertEqual(result["fit_status"], "one_direction")
        self.assertIsNone(result["cda"])
        # Der Vergleich geht trotzdem: gleiche Richtung, gleicher Fehler.
        self.assertEqual(_position(result, "drops")["comparison"]["status"], "ok")

    def test_without_weather_the_whole_wind_is_searched(self):
        result = analyse(inputs(*simulate(SQUARE, alternate()), hourly={}))

        self.assertFalse(result["weather"])
        self.assertAlmostEqual(result["cda"], CDA["hoods"], delta=0.015)
        self.assertAlmostEqual(
            result["wind_error"]["speed_ms"], TRUE_WIND_MS, delta=0.4
        )


class UnmarkedRideTests(SimpleTestCase):
    def test_changes_are_suggested_when_the_ride_has_no_markers(self):
        times, latlngs, watts, alt, _ = simulate(
            [(0, 1200)], lambda t, leg: "hoods" if t < 600 else "drops"
        )
        result = analyse(inputs(times, latlngs, watts, alt, []))

        self.assertIsNone(result["base"])
        self.assertEqual(result["positions"][0]["name"], "Ohne Markierung")
        self.assertTrue(result["suggestions"])
        first = result["suggestions"][0]
        self.assertAlmostEqual(first["t"], 600, delta=60)
        self.assertLess(first["change_pct"], -6)


class UnmarkedPitfallTests(SimpleTestCase):
    """Die zwei Fälle, die beim Durchklicken der Fahrt-Seite falsche Zahlen zeigten."""

    def test_noise_alone_suggests_no_change(self):
        times, latlngs, watts, alt, _ = simulate(
            SQUARE, lambda t, leg: "hoods", noise=0.05, seed=7
        )
        result = analyse(inputs(times, latlngs, watts, alt, []))

        self.assertEqual(result["suggestions"], [])

    def test_change_together_with_a_turn_gives_no_absolute_cda(self):
        """
        Unterlenker genau ab der Kurve: ohne Marke kann der Fit das nicht vom Wind
        unterscheiden. Vorher stand hier „CdA 0,13, Windmodell 4,8 m/s daneben“.
        """
        legs = [(0, 900), (90, 900)]
        times, latlngs, watts, alt, _ = simulate(
            legs, lambda t, leg: ["hoods", "drops"][leg], noise=0.04, seed=3
        )
        for hourly in ({}, None):
            result = analyse(inputs(times, latlngs, watts, alt, [], hourly=hourly))
            self.assertIsNone(result["cda"])
            self.assertNotEqual(result["fit_status"], "ok")


class StatusTests(SimpleTestCase):
    def test_no_power(self):
        times, latlngs, watts, alt, markers = simulate(SQUARE, alternate())
        result = analyse(inputs(times, latlngs, None, alt, markers))
        self.assertEqual(result["status"], "no_power")

    def test_no_altitude(self):
        times, latlngs, watts, alt, markers = simulate(SQUARE, alternate())
        result = analyse(inputs(times, latlngs, watts, None, markers))
        self.assertEqual(result["status"], "no_altitude")

    def test_too_few_calm_segments(self):
        times, latlngs, watts, alt, markers = simulate(
            [(0, 600)], alternate(), power=60.0
        )
        result = analyse(inputs(times, latlngs, watts, alt, markers))
        self.assertEqual(result["status"], "too_few_segments")


class MarkerValidationTests(SimpleTestCase):
    def test_sorted_and_named(self):
        marks = validate_markers([{"t": 30, "key": "drops"}, {"t": 0, "key": "hoods"}])
        self.assertEqual([m["key"] for m in marks], ["hoods", "drops"])
        self.assertEqual(marks[1]["name"], "Unterlenker")

    def test_rejects_unknown_key_and_negative_time(self):
        with self.assertRaises(ValueError):
            validate_markers([{"t": 0, "key": "superman"}])
        with self.assertRaises(ValueError):
            validate_markers([{"t": -1, "key": "hoods"}])
