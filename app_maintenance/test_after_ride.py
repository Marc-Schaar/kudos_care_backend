"""
Tests für den Satz nach dem Speichern (`GET /api/activities/<id>/after-ride/`).

Die Wetter-km rechnet im Betrieb ein Celery-Task kurz nach dem Speichern nach. Die Antwort
muss vorher und nachher gleich lauten, sonst stünde am Lenker etwas anderes als eine Minute
später in der Werkstatt.
"""

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from app_maintenance.api.services import WeatherWearService
from app_maintenance.models import (
    Component,
    ComponentCategory,
    ComponentCheck,
    ComponentSlot,
    ComponentTemplate,
    MaintenanceInterval,
    WeatherSensitivityCoefficient,
)
from app_maintenance.testing import MaintenanceTestCase

RAINY = {
    "precipitation": [6.0, 7.0],
    "temperature_2m": [12.0, 13.0],
    "wind_speed_10m": [10.0, 11.0],
}
DRY = RAINY | {"precipitation": [0.0, 0.0]}


class AfterRideTests(MaintenanceTestCase):
    def setUp(self):
        super().setUp()
        for category, rain in (
            (ComponentCategory.DRIVETRAIN, 0.5),
            (ComponentCategory.WHEELS, 0.1),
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
        self.chain = self.part("Kette", ComponentCategory.DRIVETRAIN, 1000)

    def part(self, name: str, category: str, warn_km: int) -> Component:
        template = ComponentTemplate.objects.create(
            name=name, category=category, warn_km=warn_km
        )
        return Component.objects.create(
            slot=ComponentSlot.objects.create(bike=self.bike, template=template),
            installed_at=self.days_ago(300),
        )

    def recompute(self) -> None:
        """Was Celery nach dem Speichern tut."""
        for component in Component.objects.filter(slot__bike=self.bike):
            WeatherWearService.recompute_component(component)

    def after(self, ride) -> dict:
        response = self.client.get(f"/api/activities/{ride.pk}/after-ride/")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_names_the_part_the_weather_hit_hardest(self):
        self.part("Reifen", ComponentCategory.WHEELS, 4000)
        self.part("Kassette", ComponentCategory.DRIVETRAIN, 9000)

        result = self.after(self.ride(40, weather=RAINY))

        self.assertEqual(result["bike_id"], self.bike.pk)
        self.assertEqual(result["distance_km"], 40.0)
        self.assertEqual(result["part_count"], 3)
        self.assertTrue(result["weather_known"])
        # Kette und Kassette tragen denselben Aufschlag, die Kette ist früher dran.
        self.assertEqual(result["hardest_hit"]["name"], "Kette")
        self.assertEqual(result["hardest_hit"]["driver"], "rain")
        self.assertGreater(result["hardest_hit"]["counted_km"], 40)

    def test_dry_ride_hits_nothing(self):
        result = self.after(self.ride(40, weather=DRY))
        self.assertIsNone(result["hardest_hit"])
        self.assertTrue(result["weather_known"])

    def test_without_weather_it_says_so(self):
        result = self.after(self.ride(40))
        self.assertIsNone(result["hardest_hit"])
        self.assertFalse(result["weather_known"])

    def test_same_answer_before_and_after_the_recompute(self):
        """Erst mit dem Regen überfällig: 970 km + 40 km, im Regen gezählt."""
        self.ride(970, days_ago=10)
        self.recompute()
        ride = self.ride(20, weather=RAINY)

        before = self.after(ride)
        self.advance(minutes=1)
        self.recompute()

        self.assertEqual(
            before["due"],
            [
                {
                    "key": f"part-{self.chain.pk}",
                    "title": "Kette",
                    "status": "critical",
                    "new": True,
                }
            ],
        )
        self.assertEqual(self.after(ride), before)

    def test_what_was_overdue_before_is_not_new(self):
        self.ride(1200, days_ago=10)
        self.recompute()
        due = self.after(self.ride(20))["due"]
        self.assertEqual([item["new"] for item in due], [False])

    def test_new_things_come_first(self):
        tyre = self.part("Reifen", ComponentCategory.WHEELS, 900)
        MaintenanceInterval.objects.create(
            bike=self.bike, label="Kette ölen", interval_km=930
        )
        self.ride(920, days_ago=10)
        self.recompute()

        due = self.after(self.ride(20))["due"]

        self.assertEqual(
            [(item["title"], item["status"], item["new"]) for item in due],
            [
                ("Kette ölen", "critical", True),
                (tyre.slot.display_name, "critical", False),
                ("Kette", "warn", False),
            ],
        )

    def test_ride_from_before_the_last_check_does_not_count(self):
        """Nachgereichte Fahrt von vor der Prüfung: das Teil gilt als geprüft."""
        self.ride(970, days_ago=40)
        self.recompute()
        ComponentCheck.objects.create(
            component=self.chain,
            checked_at=self.days_ago(5),
            checked_at_weather_wear_km=970.0,
            condition_pct=100,
        )
        self.advance(minutes=1)
        self.assertEqual(
            self.after(self.ride(900, days_ago=20, weather=RAINY))["due"], []
        )

    def test_ride_without_bike_or_parts(self):
        ride = self.ride(40, weather=RAINY)
        ride.bike = None
        ride.save()
        result = self.after(ride)
        self.assertEqual(result["part_count"], 0)
        self.assertEqual(result["due"], [])
        self.assertIsNone(result["hardest_hit"])

    @override_settings(BILLING_ENFORCED=True)
    def test_free_without_pro(self):
        self.after(self.ride(40, weather=RAINY))

    def test_someone_elses_ride_stays_hidden(self):
        ride = self.ride(40)
        self.login(self.make_profile())
        response = self.client.get(f"/api/activities/{ride.pk}/after-ride/")
        self.assertEqual(response.status_code, 404)

    def test_needs_an_account(self):
        ride = self.ride(40)
        self.client.logout()
        response = self.client.get(f"/api/activities/{ride.pk}/after-ride/")
        self.assertIn(response.status_code, (401, 403))

    def test_more_parts_cost_no_more_queries(self):
        def queries() -> int:
            with CaptureQueriesContext(connection) as captured:
                self.after(ride)
            return len(captured)

        ride = self.ride(40, weather=RAINY)
        with_one_part = queries()
        for name in ("Kassette", "Kettenblätter", "Innenlager"):
            self.part(name, ComponentCategory.DRIVETRAIN, 5000)
        self.assertEqual(queries(), with_one_part)
