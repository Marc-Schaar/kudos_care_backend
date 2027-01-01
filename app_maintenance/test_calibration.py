"""
Prüfungen mit Messwert, Restlebensdauer nach der Prüfung, eigene Lebensdauer und die
Kalibrierung des Regengewichts (api/life.py, api/calibration.py).
"""

from io import StringIO
from unittest.mock import patch

import numpy as np
from django.core.management import call_command
from django.test import SimpleTestCase
from django.utils import timezone

from app_dashboard.models import RideSource
from app_maintenance.api import calibration
from app_maintenance.api.calibration import PartData, fit_rain
from app_maintenance.api.tasks import recompute_after_calibration
from app_maintenance.measurement import (
    MeasureKind,
    condition_from_measure,
    consumed_pct,
)
from app_maintenance.models import (
    CalibrationRun,
    CalibrationStatus,
    Component,
    ComponentSlot,
    ComponentTemplate,
    WeatherSensitivityCoefficient,
)
from app_maintenance.testing import MaintenanceTestCase

P = "/api/maintenance"
DRY = {
    "precipitation": [0.0],
    "temperature_2m": [15.0],
    "wind_speed_10m": [5.0],
}
WET = DRY | {"precipitation": [2.0]}


class MeasurementTests(SimpleTestCase):
    def test_chain_gauge(self):
        kind = MeasureKind.CHAIN_WEAR
        self.assertEqual(condition_from_measure(kind, 0.5, 10), 33)
        self.assertEqual(condition_from_measure(kind, 0.75, 10), 0)
        self.assertAlmostEqual(consumed_pct(kind, 1.0, 0), 133.3, places=1)

    def test_below_half_a_percent_is_only_a_lower_bound(self):
        kind = MeasureKind.CHAIN_WEAR
        self.assertEqual(condition_from_measure(kind, 0, 20), 80)
        self.assertEqual(condition_from_measure(kind, 0, 95), 33)
        self.assertIsNone(condition_from_measure(kind, 0, None))
        self.assertIsNone(consumed_pct(kind, 0, 80))

    def test_pad_thickness(self):
        kind = MeasureKind.PAD_MM
        self.assertEqual(condition_from_measure(kind, 2.4, None), 100)
        self.assertEqual(condition_from_measure(kind, 1.25, None), 50)
        self.assertEqual(condition_from_measure(kind, 0.3, None), 0)

    def test_free_percentage_from_before_does_not_count(self):
        self.assertIsNone(consumed_pct("", None, 40))


class CheckTestCase(MaintenanceTestCase):
    def setUp(self):
        super().setUp()
        self.chain = self.mount("Kette")

    def mount(self, name: str, **fields) -> Component:
        template = ComponentTemplate.objects.get(name=name, owner__isnull=True)
        slot, _ = ComponentSlot.objects.get_or_create(bike=self.bike, template=template)
        return Component.objects.create(
            slot=slot, installed_at=self.days_ago(300), **fields
        )

    def check(self, body: dict, component: Component | None = None, expect=200):
        component = component or self.chain
        response = self.client.post(
            f"{P}/components/{component.pk}/check/", body, format="json"
        )
        self.assertEqual(response.status_code, expect, response.data)
        self.advance(minutes=1)
        return response.data


class RemainingLifeAfterCheckTests(CheckTestCase):
    def test_condition_limits_what_is_left(self):
        self.ride(1000)
        data = self.check({"condition_pct": 20})
        self.assertEqual(data["warn_status_overall"], "ok")
        self.assertEqual(data["wear_basis"]["limit"], 400)
        self.ride(410)
        data = self.client.get(f"{P}/components/{self.chain.pk}/").data
        self.assertEqual(data["warn_status_overall"], "critical")

    def test_own_interval_wins(self):
        data = self.check({"condition_pct": 20, "snooze_km": 900})
        self.assertEqual(data["wear_basis"]["limit"], 900)

    def test_without_condition_the_full_life_counts_again(self):
        self.assertEqual(self.check({})["wear_basis"]["limit"], 2000)

    def test_worn_out_is_due_at_once(self):
        data = self.check({"condition_pct": 0})
        self.assertEqual(data["warn_status_overall"], "critical")
        self.assertGreaterEqual(data["wear_basis"]["used"], data["wear_basis"]["limit"])

    def test_server_converts_the_reading(self):
        self.ride(500, weather=DRY)
        data = self.check({"measure_kind": "chain_wear", "measure_value": 0.5})
        self.assertEqual(data["condition_pct"], 33)
        self.assertEqual(self.chain.checks.get().shown_wear_pct, 25.0)

    def test_rejects_wrong_readings(self):
        self.check({"measure_kind": "chain_wear", "measure_value": 0.6}, expect=400)
        self.check({"measure_kind": "chain_wear"}, expect=400)
        self.check({"measure_kind": "pad_mm", "measure_value": 1}, expect=400)

    def test_catalog_knows_how_to_measure(self):
        kinds = dict(
            ComponentTemplate.objects.catalog().values_list("name", "measure_kind")
        )
        self.assertEqual(kinds["Kette"], "chain_wear")
        self.assertEqual(kinds["Bremsbeläge Scheibe vorne"], "pad_mm")
        self.assertEqual(kinds["Reifen vorne"], "estimate")


class LifeEstimateTests(CheckTestCase):
    def estimate(self) -> dict:
        response = self.client.get(f"{P}/components/{self.chain.pk}/life-estimate/")
        self.assertEqual(response.status_code, 200)
        return response.data

    def test_suggests_a_longer_life_from_own_readings(self):
        self.ride(1500, weather=DRY)
        self.check({"measure_kind": "chain_wear", "measure_value": 0.5})
        self.assertIsNone(self.estimate()["suggested_warn_km"])  # eine reicht nicht
        self.ride(1000, weather=DRY)
        self.check({"measure_kind": "chain_wear", "measure_value": 0.75})
        data = self.estimate()
        self.assertEqual(data["check_count"], 2)
        self.assertGreater(data["suggested_warn_km"], 2200)
        self.assertLess(data["suggested_warn_km"], 2700)

    def test_silent_when_the_catalog_fits(self):
        self.ride(1333, weather=DRY)
        self.check({"measure_kind": "chain_wear", "measure_value": 0.5})
        self.ride(667, weather=DRY)
        self.check({"measure_kind": "chain_wear", "measure_value": 0.75})
        self.assertIsNone(self.estimate()["suggested_warn_km"])

    def test_foreign_part_is_404_and_login_required(self):
        url = f"{P}/components/{self.chain.pk}/life-estimate/"
        self.login(self.make_profile())
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.logout()
        self.assertIn(self.client.get(url).status_code, (401, 403))


def simulated_parts(count: int, rain: float, seed: int = 1) -> list[PartData]:
    """Teile mit bekanntem wahrem Regengewicht, streuender Lebensdauer und Messfehler."""
    rng = np.random.default_rng(seed)
    parts = []
    for i in range(count):
        n = 24
        km = rng.uniform(40, 90, n)
        wet = np.where(rng.random(n) < rng.uniform(0, 0.6), 1.0, 0.0)
        worn = np.cumsum(km * np.clip(1 + rain * wet, 1, 3)) / 2000 * 100
        speed = np.exp(rng.normal(0, 0.35))
        cutoffs = [8, 16, 24]
        parts.append(
            PartData(
                profile_id=i // 2,
                template_id=1,
                warn_km=2000,
                km=km,
                base=np.ones(n),
                rain=wet,
                cutoffs=cutoffs,
                used=[speed * worn[c - 1] + rng.normal(0, 10) for c in cutoffs],
                errors=[10.0] * 3,
            )
        )
    return parts


class FitRainTests(SimpleTestCase):
    def test_finds_the_true_weight(self):
        fit = fit_rain(simulated_parts(400, rain=1.5), current=0.9)
        self.assertAlmostEqual(fit.rain, 1.5, delta=0.25)
        self.assertLess(fit.std_error, 0.2)
        self.assertGreater(fit.holdout_gain, 2)

    def test_stays_put_when_the_weight_is_right(self):
        fit = fit_rain(simulated_parts(400, rain=0.9), current=0.9)
        self.assertAlmostEqual(fit.rain, 0.9, delta=0.2)
        self.assertLess(fit.holdout_gain, 2)

    def test_few_parts_say_little(self):
        fit = fit_rain(simulated_parts(10, rain=1.5), current=0.9)
        self.assertGreater(fit.std_error, 0.2)


class CalibrationRunTests(CheckTestCase):
    def setUp(self):
        super().setUp()
        self.coeff = WeatherSensitivityCoefficient.objects.get(category="drivetrain")
        self.profile.calibration_consent_at = timezone.now()
        self.profile.save()

    def ride_and_measure(self, source=RideSource.RECORDER, weather=WET):
        self.ride(800, weather=weather, source=source)
        self.check({"measure_kind": "chain_wear", "measure_value": 0.5})

    def parts(self) -> int:
        return len(calibration.collect_parts(self.coeff))

    def test_counts_consenting_users_only(self):
        self.ride_and_measure()
        self.assertEqual(self.parts(), 1)
        self.profile.calibration_consent_at = None
        self.profile.save()
        self.assertEqual(self.parts(), 0)

    def test_never_uses_strava_rides(self):
        self.ride_and_measure(source=RideSource.STRAVA)
        self.assertEqual(self.parts(), 0)

    def test_needs_weather_and_a_known_past(self):
        self.ride_and_measure(weather=None)
        self.assertEqual(self.parts(), 0)

    def test_skips_used_parts(self):
        self.ride_and_measure()
        Component.objects.update(prior_km=300)
        self.assertEqual(self.parts(), 0)

    def test_rides_enter_with_rain_factor_and_cutoff(self):
        self.ride_and_measure()
        self.ride(100, weather=DRY, source=RideSource.RECORDER)
        part = calibration.collect_parts(self.coeff)[0]
        self.assertEqual(part.cutoffs, [1])
        self.assertEqual(list(part.rain), [1.5, 0.0])

    def test_too_little_data_blocks_and_changes_nothing(self):
        self.ride_and_measure()
        out = StringIO()
        call_command("calibrate_wear", category="drivetrain", stdout=out)
        run = CalibrationRun.objects.get()
        self.assertEqual(run.status, CalibrationStatus.BLOCKED)
        self.assertIn("1 von 300 Teilen", out.getvalue())
        with self.assertRaises(calibration.CalibrationError):
            calibration.apply_run(run)
        self.coeff.refresh_from_db()
        self.assertEqual(self.coeff.rain_sensitivity, 0.9)

    def test_dry_run_saves_nothing(self):
        call_command("calibrate_wear", dry_run=True, stdout=StringIO())
        self.assertFalse(CalibrationRun.objects.exists())

    def test_enough_data_becomes_a_limited_proposal(self):
        parts = simulated_parts(400, rain=1.5)
        with patch.object(calibration, "collect_parts", return_value=parts):
            run = calibration.calibrate("drivetrain")
        self.assertEqual(run.blockers, [])
        self.assertEqual(run.status, CalibrationStatus.DRAFT)
        self.assertEqual(run.proposed_rain, 1.1)

    def draft(self, rain=1.1, old=0.9) -> CalibrationRun:
        return CalibrationRun.objects.create(
            category="drivetrain",
            status=CalibrationStatus.DRAFT,
            old_rain=old,
            proposed_rain=rain,
            check_count=900,
        )

    def test_preview_matches_what_happens_and_writes_nothing(self):
        # 850 km bei Faktor 1,5: 1.998 Wetter-km mit 0,9 (warn), 2.253 mit 1,1.
        self.ride(850, weather=WET)
        client_view = f"{P}/components/{self.chain.pk}/"
        calibration.WeatherWearService.recompute_component(self.chain)
        before = Component.objects.get(pk=self.chain.pk).weather_wear_km
        self.assertEqual(
            calibration.preview_status_changes(self.coeff, 1.1), {"warn → critical": 1}
        )
        self.assertEqual(
            Component.objects.get(pk=self.chain.pk).weather_wear_km, before
        )

        with (
            patch.object(recompute_after_calibration, "delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            calibration.apply_run(self.draft())
        delay.assert_called_once_with("drivetrain")
        recompute_after_calibration("drivetrain")
        data = self.client.get(client_view).data
        self.assertEqual(data["warn_status_overall"], "critical")
        # Umgesprungen durch die Rechnung, nicht durchs Fahren: keine Mail.
        self.chain.refresh_from_db()
        self.assertEqual(self.chain.last_warn_notified_status, "critical")

    def test_unchanged_warning_still_gets_its_mail(self):
        self.ride(1900, weather=DRY)
        calibration.WeatherWearService.recompute_component(self.chain)
        recompute_after_calibration("drivetrain")
        self.chain.refresh_from_db()
        self.assertEqual(self.chain.last_warn_notified_status, "")

    def test_apply_and_roll_back(self):
        run = self.draft()
        with patch.object(recompute_after_calibration, "delay"):
            calibration.apply_run(run)
            self.coeff.refresh_from_db()
            self.assertEqual(self.coeff.rain_sensitivity, 1.1)
            self.assertEqual(self.coeff.calibration_sample_count, 900)
            with self.assertRaises(calibration.CalibrationError):
                calibration.apply_run(run)
            calibration.roll_back_run(run)
        self.coeff.refresh_from_db()
        self.assertEqual(self.coeff.rain_sensitivity, 0.9)
        self.assertIsNone(self.coeff.last_calibrated_at)

    def test_outdated_proposal_is_refused(self):
        with self.assertRaises(calibration.CalibrationError):
            calibration.apply_run(self.draft(old=0.8))


class CalibrationConsentTests(MaintenanceTestCase):
    def test_off_by_default_and_switchable(self):
        url = "/api/strava/me/"
        self.assertFalse(self.client.get(url).data["calibration_consent"])
        data = self.client.patch(url, {"calibration_consent": True}).data
        self.assertTrue(data["calibration_consent"])
        data = self.client.patch(url, {"calibration_consent": False}).data
        self.assertFalse(data["calibration_consent"])
