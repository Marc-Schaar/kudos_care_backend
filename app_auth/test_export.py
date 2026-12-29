"""
Datenexport (Art. 20 DSGVO, `app_auth/export.py`): alles vom Konto, nichts Geheimes,
nichts von anderen.
"""

import json
from datetime import date, timedelta

from django.contrib.gis.geos import LineString, Point
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APITestCase

from app_auth.testing import make_profile
from app_dashboard.models import Ride, RideSource, RideStream
from app_maintenance.models import (
    Bike,
    Component,
    ComponentCategory,
    ComponentSlot,
    ComponentTemplate,
)
from app_radcomputer.models import RadcomputerSettings, SavedPlace, SavedWorkout

URL = "/api/auth/export/"


class DataExportTests(APITestCase):
    def setUp(self):
        cache.clear()  # Drossel zwischen den Tests zurücksetzen
        self.profile = make_profile(
            strava_athlete_id=8080,
            access_token="geheim-access",
            refresh_token="geheim-refresh",
            email="fahrer@example.org",
            rider_weight_kg=72,
        )
        self.bike = Bike.objects.create(athlete=self.profile, name="Renner")
        template = ComponentTemplate.objects.create(
            name="Kette", category=ComponentCategory.DRIVETRAIN, warn_km=3000
        )
        slot = ComponentSlot.objects.create(bike=self.bike, template=template)
        Component.objects.create(
            slot=slot, brand="KMC", installed_at=date.today() - timedelta(days=10)
        )
        ride = Ride.objects.create(
            name="Abendrunde",
            athlete=self.profile,
            bike=self.bike,
            source=RideSource.STRAVA,
            strava_id=123,
            distance=25_000,
            start_date=timezone.now() - timedelta(days=1),
            track=LineString((7.0, 50.0), (7.1, 50.1), srid=4326),
            start_latlng=Point(7.0, 50.0, srid=4326),
        )
        RideStream.objects.create(
            ride=ride,
            latlngs=[[50.0, 7.0], [50.1, 7.1]],
            time_series=[0, 1],
            watts=[200, 210],
        )
        place = SavedPlace(profile=self.profile)
        place.data = {"name": "Zuhause", "lat": 50.0, "lon": 7.0}
        place.save()
        RadcomputerSettings.objects.create(profile=self.profile)
        SavedWorkout.objects.create(
            profile=self.profile, name="Sweetspot", file_name="s.zwo", content="<x/>"
        )

        other = make_profile(strava_athlete_id=9090)
        Ride.objects.create(name="Fremde Fahrt", athlete=other)

    def _export(self):
        self.client.force_authenticate(self.profile.user)
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        body = b"".join(response.streaming_content).decode("utf-8")
        return response, body

    def test_everything_of_the_account_is_in_the_file(self):
        response, body = self._export()
        data = json.loads(body)

        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertEqual(data["format"], "kudos-care-export")
        self.assertEqual(data["account"]["email"], "fahrer@example.org")
        self.assertEqual(data["account"]["profile"]["rider_weight_kg"], 72)
        self.assertEqual(data["strava_connection"]["athlete_id"], 8080)
        self.assertEqual([b["name"] for b in data["bikes"]], ["Renner"])
        self.assertEqual(data["components"][0]["brand"], "KMC")
        self.assertTrue(data["component_usage_periods"])
        self.assertEqual(data["saved_workouts"][0]["name"], "Sweetspot")
        self.assertIsNotNone(data["radcomputer_settings"])

        [ride] = data["rides"]
        self.assertEqual(ride["name"], "Abendrunde")
        self.assertEqual(ride["track"]["type"], "LineString")
        self.assertEqual(ride["stream"]["watts"], [200, 210])

    def test_saved_places_are_readable(self):
        _, body = self._export()
        [place] = json.loads(body)["saved_places"]
        self.assertEqual(place["name"], "Zuhause")
        self.assertNotIn("ciphertext", place)

    def test_no_secrets_and_nothing_of_others(self):
        _, body = self._export()

        for secret in ("geheim-access", "geheim-refresh", "ciphertext", "password"):
            self.assertNotIn(secret, body)
        self.assertNotIn("Fremde Fahrt", body)
        # Mit Feldnamen: die nackte Zahl steht auch mal in einem Zeitstempel.
        self.assertNotIn('"athlete_id": 9090', body)

    def test_account_without_rides_or_strava(self):
        profile = make_profile()
        self.client.force_authenticate(profile.user)
        response = self.client.get(URL)
        data = json.loads(b"".join(response.streaming_content))

        self.assertIsNone(data["strava_connection"])
        self.assertEqual(data["rides"], [])

    def test_requires_login(self):
        self.assertIn(self.client.get(URL).status_code, (401, 403))
