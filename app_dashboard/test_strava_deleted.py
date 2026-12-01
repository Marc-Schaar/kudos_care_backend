"""
Auf Strava Gelöschtes verschwindet auch hier (`api/strava_deleted.py`, Policy §6.2/§6.3).

Der Stream-Backfill bekommt für gelöschte Aktivitäten ein 404. Erst wenn auch die
Aktivität selbst 404 liefert, wird entfernt — Strava-Fahrten gelöscht, eigene entknüpft.
"""

from datetime import timedelta
from io import StringIO
from unittest.mock import MagicMock, patch

import requests
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from app_auth.testing import make_profile
from app_dashboard.api.strava_deleted import forget_strava_activity
from app_dashboard.models import Ride, RideSource

COMMAND = "app_dashboard.management.commands.backfill_ride_streams"


def _http_error(code):
    response = MagicMock(status_code=code)
    return requests.HTTPError(response=response)


class ForgetStravaActivityTests(TestCase):
    def setUp(self):
        self.profile = make_profile(strava_athlete_id=5151)
        self.other = make_profile(strava_athlete_id=5252)

    def ride(self, profile, source, strava_id):
        return Ride.objects.create(
            name="Runde",
            athlete=profile,
            source=source,
            strava_id=strava_id,
            start_date=timezone.now() - timedelta(days=1),
        )

    @patch("app_maintenance.api.tasks.recompute_weather_wear_for_bike.delay")
    def test_strava_ride_is_deleted_own_ride_is_unlinked(self, _):
        strava_ride = self.ride(self.profile, RideSource.STRAVA, 1)
        own_ride = self.ride(self.profile, RideSource.RECORDER, 2)

        self.assertEqual(forget_strava_activity(1, profile=self.profile), (1, 0))
        self.assertEqual(forget_strava_activity(2, athlete_id=5151), (0, 1))

        self.assertFalse(Ride.objects.filter(pk=strava_ride.pk).exists())
        own_ride.refresh_from_db()
        self.assertIsNone(own_ride.strava_id)

    @patch("app_maintenance.api.tasks.recompute_weather_wear_for_bike.delay")
    def test_other_athletes_are_untouched(self, _):
        theirs = self.ride(self.other, RideSource.STRAVA, 3)

        forget_strava_activity(3, profile=self.profile)

        self.assertTrue(Ride.objects.filter(pk=theirs.pk).exists())


@patch("app_maintenance.api.tasks.recompute_weather_wear_for_bike.delay")
class BackfillRemovesDeletedActivitiesTests(TestCase):
    def setUp(self):
        self.profile = make_profile(strava_athlete_id=6161)
        self.ride = Ride.objects.create(
            name="Weg",
            athlete=self.profile,
            source=RideSource.STRAVA,
            strava_id=99,
            start_date=timezone.now() - timedelta(days=1),
        )

    def _run(self, stream_error, activity_status):
        out = StringIO()
        with (
            patch(
                f"{COMMAND}.StravaStreamService.fetch_activity_streams",
                side_effect=stream_error,
            ),
            patch(
                f"{COMMAND}.strava_get",
                return_value=MagicMock(status_code=activity_status),
            ),
        ):
            call_command(
                "backfill_ride_streams", "--pause", "0", stdout=out, stderr=StringIO()
            )
        return out.getvalue()

    def test_activity_gone_at_strava_is_removed(self, _):
        output = self._run(_http_error(404), 404)

        self.assertFalse(Ride.objects.filter(pk=self.ride.pk).exists())
        self.assertIn("1 bei Strava gelöscht", output)

    def test_streams_404_but_activity_still_there_keeps_the_ride(self, _):
        output = self._run(_http_error(404), 200)

        self.assertTrue(Ride.objects.filter(pk=self.ride.pk).exists())
        self.assertIn("1 fehlgeschlagen", output)

    def test_other_errors_keep_the_ride(self, _):
        self._run(_http_error(429), 404)

        self.assertTrue(Ride.objects.filter(pk=self.ride.pk).exists())
