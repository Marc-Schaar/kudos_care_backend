"""
Keine KI auf Daten von Strava und Wahoo (`api/partner_policy.py`, Stravas API Policy §5.3,
Wahoos API Agreement §6).

Kernfälle: eine Fahrt aus Strava bekommt keinen KI-Text, auch nicht aus dem Cache; eine
selbst aufgezeichnete und danach hochgeladene Fahrt schon. Teile und Räder hängen an den
Fahrten in ihren Nutzungszeiträumen, eine Strava-Fahrt vor dem Einbau zählt nicht.
"""

import importlib
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

from django.apps import apps
from django.utils import timezone
from rest_framework.test import APITestCase

from app_auth.testing import make_profile
from app_dashboard.models import Ride, RideSource
from app_maintenance.models import (
    Bike,
    BikeType,
    Component,
    ComponentCategory,
    ComponentSlot,
    ComponentTemplate,
)

CODE = "strava_data_no_ai"


class StravaPolicyTestBase(APITestCase):
    def setUp(self):
        self.profile = make_profile(
            strava_athlete_id=4242, ai_consent_at=timezone.now()
        )
        self.client.force_authenticate(self.profile.user)
        self.bike = Bike.objects.create(
            athlete=self.profile, name="Rad", bike_type=BikeType.ROAD
        )
        template = ComponentTemplate.objects.create(
            name="Kette", category=ComponentCategory.DRIVETRAIN, warn_km=3000
        )
        self.slot = ComponentSlot.objects.create(bike=self.bike, template=template)
        self.component = Component.objects.create(
            slot=self.slot,
            installed_at=date.today() - timedelta(days=30),
            weather_wear_ride_count=1,
            weather_wear_km=10.0,
            weather_wear_computed_at=timezone.now(),
        )

    def ride(self, source, days_ago=5, **fields):
        return Ride.objects.create(
            name="Runde",
            distance=20_000,
            elapsed_time=3600,
            start_date=timezone.now() - timedelta(days=days_ago),
            athlete=self.profile,
            bike=self.bike,
            source=source,
            weather_data={"precipitation": [0.0], "temperature_2m": [15.0]},
            **fields,
        )


class RideTextTests(StravaPolicyTestBase):
    def _provider(self):
        provider = MagicMock()
        provider.generate_text.return_value = "Schöne Runde."
        return patch("app_dashboard.api.views.get_ai_provider", return_value=provider)

    def test_strava_ride_gets_no_summary(self):
        ride = self.ride(RideSource.STRAVA, strava_id=1)
        with self._provider() as get_provider:
            response = self.client.get(f"/api/activities/{ride.id}/summary/")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], CODE)
        get_provider.return_value.generate_text.assert_not_called()

    def test_the_same_holds_for_a_ride_from_wahoo(self):
        ride = self.ride(RideSource.WAHOO, ai_summary="Alt")
        with self._provider() as get_provider:
            summary = self.client.get(f"/api/activities/{ride.id}/summary/")
            impact = self.client.get(f"/api/activities/{ride.id}/wear-impact/")

        self.assertEqual(summary.data["code"], CODE)
        self.assertTrue(impact.data["strava_data"])
        get_provider.return_value.generate_text.assert_not_called()

    def test_a_ride_from_wahoo_does_not_go_on_to_strava(self):
        ride = self.ride(RideSource.WAHOO)
        response = self.client.post(f"/api/activities/{ride.id}/strava-upload/")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], "wahoo_ride")

    def test_cached_summary_of_a_strava_ride_is_not_served(self):
        ride = self.ride(RideSource.STRAVA, strava_id=1, ai_summary="Alt")
        response = self.client.get(f"/api/activities/{ride.id}/summary/")

        self.assertEqual(response.status_code, 403)
        self.assertNotIn("summary", response.data)

    def test_recorded_ride_uploaded_to_strava_still_gets_a_summary(self):
        ride = self.ride(RideSource.RECORDER, strava_id=2)
        with self._provider():
            response = self.client.get(f"/api/activities/{ride.id}/summary/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["summary"], "Schöne Runde.")

    def test_wear_impact_keeps_the_numbers_without_text(self):
        ride = self.ride(RideSource.STRAVA, strava_id=3)
        with patch("app_dashboard.api.views.generate_reviewed_text") as generate:
            response = self.client.get(f"/api/activities/{ride.id}/wear-impact/")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["strava_data"])
        self.assertEqual(response.data["summary"], "")
        self.assertTrue(response.data["breakdown"]["component_count"])
        generate.assert_not_called()


class ComponentAndBikeTextTests(StravaPolicyTestBase):
    URLS = (
        "/api/maintenance/components/{c}/weather-explanation/",
        "/api/maintenance/components/{c}/check-instructions/",
        "/api/maintenance/bikes/{b}/condition-report/",
    )

    def _get_all(self):
        responses = []
        with patch(
            "app_maintenance.api.views.generate_reviewed_text", return_value="Text"
        ) as generate:
            for url in self.URLS:
                responses.append(
                    self.client.get(url.format(c=self.component.pk, b=self.bike.pk))
                )
        return responses, generate

    def test_strava_ride_on_the_part_blocks_every_text(self):
        self.ride(RideSource.STRAVA, strava_id=10)
        responses, generate = self._get_all()

        for response in responses:
            self.assertEqual(response.status_code, 403, response.data)
            self.assertEqual(response.data["code"], CODE)
        generate.assert_not_called()

    def test_so_does_one_from_wahoo(self):
        self.ride(RideSource.WAHOO)
        responses, generate = self._get_all()

        self.assertEqual({response.status_code for response in responses}, {403})
        generate.assert_not_called()

    def test_own_rides_only_are_fine(self):
        self.ride(RideSource.FILE)
        responses, generate = self._get_all()

        for response in responses:
            self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(generate.call_count, 3)

    def test_strava_ride_before_the_part_was_mounted_does_not_count(self):
        self.ride(RideSource.STRAVA, days_ago=90, strava_id=11)
        self.ride(RideSource.MANUAL)
        responses, _ = self._get_all()

        for response in responses:
            self.assertEqual(response.status_code, 200, response.data)


class DropStoredTextsMigrationTests(StravaPolicyTestBase):
    def test_texts_from_strava_data_are_removed(self):
        migration = importlib.import_module(
            "app_maintenance.migrations.0033_drop_ai_texts_from_strava_data"
        )
        strava_ride = self.ride(
            RideSource.STRAVA, strava_id=20, ai_summary="A", wear_impact_summary="B"
        )
        Bike.objects.filter(pk=self.bike.pk).update(condition_report="C")
        Component.objects.filter(pk=self.component.pk).update(
            weather_wear_explanation="D", check_instructions="E"
        )
        other_profile = make_profile()
        other_bike = Bike.objects.create(athlete=other_profile, name="Eigenes")
        own_ride = Ride.objects.create(
            name="Eigene",
            athlete=other_profile,
            bike=other_bike,
            source=RideSource.FILE,
            ai_summary="bleibt",
        )
        Bike.objects.filter(pk=other_bike.pk).update(condition_report="bleibt")

        migration.drop_texts(apps, None)

        strava_ride.refresh_from_db()
        self.bike.refresh_from_db()
        self.component.refresh_from_db()
        own_ride.refresh_from_db()
        other_bike.refresh_from_db()
        self.assertEqual(strava_ride.ai_summary, "")
        self.assertEqual(strava_ride.wear_impact_summary, "")
        self.assertEqual(self.bike.condition_report, "")
        self.assertEqual(self.component.weather_wear_explanation, "")
        self.assertEqual(self.component.check_instructions, "")
        self.assertEqual(own_ride.ai_summary, "bleibt")
        self.assertEqual(other_bike.condition_report, "bleibt")
