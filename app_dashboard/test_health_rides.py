"""
Fahrten aus Apple Health und Health Connect: dort liegt auch, was eine Uhr nebenher
aufgezeichnet hat (`api/ride_matching.py::find_overlapping_ride`).
"""

import uuid
from datetime import timedelta

from django.test import SimpleTestCase
from rest_framework import status

from app_dashboard.api.ride_matching import shared_time
from app_dashboard.api.services import link_to_local_ride
from app_dashboard.models import Ride, RideSource
from app_dashboard.ride_file_samples import make_tcx
from app_dashboard.test_ride_import import SUMMER, RideImportTestCase

HOUR = 3600


def tcx_without_places(start, active_s: int, pause_s: int, meters: float) -> bytes:
    """So schickt die App eine Fahrt ohne Strecke: Start, Ende der Bewegung, Ende."""
    points = "".join(
        f"<Trackpoint><Time>{(start + timedelta(seconds=at)).isoformat()}</Time>"
        f"<DistanceMeters>{covered}</DistanceMeters></Trackpoint>"
        for at, covered in ((0, 0), (active_s, meters), (active_s + pause_s, meters))
    )
    return (
        '<?xml version="1.0"?><TrainingCenterDatabase><Activities>'
        f'<Activity Sport="Biking"><Lap StartTime="{start.isoformat()}">'
        f"<TotalTimeSeconds>{active_s}</TotalTimeSeconds>"
        f"<DistanceMeters>{meters}</DistanceMeters><Track>{points}</Track></Lap>"
        "</Activity></Activities></TrainingCenterDatabase>"
    ).encode()


class SharedTimeTests(SimpleTestCase):
    def test_half_of_the_shorter_ride_is_the_same_ride(self):
        def shared(offset_min, minutes):
            other = SUMMER + timedelta(minutes=offset_min)
            return shared_time(SUMMER, HOUR, other, minutes * 60)

        self.assertEqual(shared(10, 60), 50 * 60)
        self.assertEqual(shared(-10, 60), 50 * 60)
        self.assertEqual(shared(20, 10), 10 * 60)  # liegt ganz darin
        self.assertEqual(shared(30, 60), 30 * 60)
        self.assertEqual(shared(31, 60), 0)
        self.assertEqual(shared(60, 60), 0)
        self.assertEqual(shared(90, 60), 0)
        self.assertEqual(shared(10, 0), 0)


class HealthRideTests(RideImportTestCase):
    def setUp(self):
        super().setUp()
        self.existing = Ride.objects.create(
            athlete=self.profile,
            name="Radcomputer",
            source=RideSource.RECORDER,
            external_id=uuid.uuid4(),
            distance=42_000,
            start_date=SUMMER,
            start_date_utc=SUMMER,
            elapsed_time=2 * HOUR,
        )

    def watch(self, start, **fields):
        fields = {"source": "apple_health", "device_name": "Apple Watch", **fields}
        content = tcx_without_places(start, 5000, 400, 38_000)
        return self.upload(content, "fahrt.tcx", **fields)

    def test_what_the_watch_recorded_alongside_is_the_same_ride(self):
        res = self.watch(SUMMER + timedelta(minutes=10))

        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(res.data["ride_id"], self.existing.pk)

    def test_the_way_home_is_another_ride(self):
        res = self.watch(SUMMER + timedelta(hours=3), bike=self.bike.pk, indoor="")

        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        ride = Ride.objects.get(pk=res.data["id"])
        self.assertEqual(ride.source, RideSource.APPLE_HEALTH)
        self.assertEqual(ride.device_name, "Apple Watch")
        # Ohne Strecke zählen Kilometer und Fahrzeit trotzdem.
        self.assertEqual(ride.distance, 38_000)
        self.assertEqual(ride.moving_time, 5000)
        self.assertEqual(ride.elapsed_time, 5400)
        self.assertEqual(ride.indoor, "")
        self.assertIsNone(ride.track)
        self.assertIsNone(ride.weather_data)
        self.recompute.assert_called_with(self.bike.pk)

    def test_a_file_someone_picks_is_only_compared_by_start(self):
        """Wer eine Datei aussucht, meint sie auch: hier rät die App nicht."""
        res = self.upload(
            make_tcx(SUMMER + timedelta(minutes=10)), "x.tcx", device_name="Apple Watch"
        )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Ride.objects.get(pk=res.data["id"]).device_name, "")

    def test_somebody_elses_ride_at_the_same_time_does_not_count(self):
        from app_auth.testing import make_profile

        self.client.force_login(make_profile(email="andere@example.com").user)

        res = self.watch(SUMMER + timedelta(minutes=10))

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)

    def test_the_check_before_bringing_them_agrees(self):
        def item(minutes, **extra):
            return {
                "external_id": str(uuid.uuid4()),
                "start": (SUMMER + timedelta(minutes=minutes)).isoformat(),
                "distance_m": 38_000,
                **extra,
            }

        alongside = item(10, elapsed_s=5400)
        file = item(10)
        home = item(180, elapsed_s=5400)
        res = self.client.post(
            "/api/activities/import/check/",
            {"rides": [alongside, file, home]},
            format="json",
        )

        self.assertEqual(res.data["known"], [alongside["external_id"]])

    def strava(self, start):
        return {
            "id": 77,
            "start_date": start.isoformat(),
            "start_date_local": start.isoformat(),
            "elapsed_time": 2 * HOUR,
            "distance": 42_000,
        }

    def test_strava_finds_the_ride_the_watch_brought_first(self):
        Ride.objects.filter(pk=self.existing.pk).update(
            source=RideSource.HEALTH_CONNECT
        )

        linked = link_to_local_ride(
            self.strava(SUMMER - timedelta(minutes=10)), self.profile
        )

        self.assertEqual(linked.pk, self.existing.pk)
        self.existing.refresh_from_db()
        self.assertEqual(self.existing.strava_id, 77)

    def test_strava_does_not_guess_for_other_rides(self):
        linked = link_to_local_ride(
            self.strava(SUMMER - timedelta(minutes=10)), self.profile
        )

        self.assertIsNone(linked)
