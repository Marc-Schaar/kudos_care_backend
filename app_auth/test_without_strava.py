"""
Ein Konto ohne Strava: die App muss vollständig funktionieren, und alles, was Strava
braucht, sagt das klar (403 `strava_not_connected`), statt abzustürzen.

Vorher fand jede View das Profil über `session["strava_athlete_id"]`; ohne Strava-Konto
gab es gar keinen Weg hinein.
"""

from rest_framework import status
from rest_framework.test import APITestCase

from app_auth.testing import make_profile
from app_dashboard.models import Ride, RideSource
from app_maintenance.models import Bike, BikeType


class AccountWithoutStravaTests(APITestCase):
    def setUp(self):
        self.profile = make_profile(email="ohne@example.com")
        self.client.force_login(self.profile.user)

    def test_me_reports_no_strava(self):
        res = self.client.get("/api/strava/me/")

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(res.data["strava_connected"])
        self.assertIsNone(res.data["athlete_id"])
        self.assertFalse(res.data["can_upload"])

    def test_bikes_and_rides_work(self):
        res = self.client.post(
            "/api/maintenance/bikes/",
            {"name": "Stadtrad", "bike_type": BikeType.CITY},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        bike = Bike.objects.get(pk=res.data["id"])
        self.assertEqual(bike.athlete_id, self.profile.pk)

        Ride.objects.create(
            name="Zur Arbeit",
            athlete=self.profile,
            bike=bike,
            distance=5000,
            source=RideSource.MANUAL,
        )
        res = self.client.get("/api/activities/")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual([r["name"] for r in res.data], ["Zur Arbeit"])

    def test_strava_endpoints_say_not_connected(self):
        for method, url in [
            ("post", "/api/strava/sync/"),
            ("get", "/api/strava/sync-status/"),
            ("get", "/api/radcomputer/routes/"),
            ("get", "/api/radcomputer/routes/1/gpx/"),
            ("get", "/api/radcomputer/upload/1/"),
        ]:
            with self.subTest(url=url):
                res = getattr(self.client, method)(url)
                self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)
                self.assertEqual(res.data["code"], "strava_not_connected")

    def test_other_accounts_stay_invisible(self):
        """Ohne Athleten-Id in der Session scopt alles über den eingeloggten User."""
        other = make_profile(strava_athlete_id=42)
        Ride.objects.create(name="Fremd", athlete=other, strava_id=1)

        res = self.client.get("/api/activities/")

        self.assertEqual(res.data, [])

    def test_new_ride_defaults_to_local_source(self):
        """Der Default darf nie `strava` sein — das würde beim Trennen gelöscht."""
        ride = Ride.objects.create(name="x", athlete=self.profile)

        self.assertEqual(ride.source, RideSource.MANUAL)
        self.assertIsNone(ride.strava_id)
